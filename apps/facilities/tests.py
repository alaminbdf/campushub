from __future__ import annotations

import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import Notification, OperationalRole, User
from apps.facilities.models import FacilityTicket, TicketTransition


@override_settings(MEDIA_ROOT=tempfile.gettempdir())
class FacilityTicketingSRSTestSuite(TestCase):
    """Covers SRS Section 35 Facility & Equipment test cases TC-UT-001 through TC-UT-005."""

    def setUp(self) -> None:
        self.stu = User.objects.create_user(
            username="ut_stu",
            institutional_id="301-11-301",
            email="utstu@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        self.it1 = User.objects.create_user(
            username="ut_it1",
            institutional_id="IT-STF-01",
            email="it1@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.IT_STAFF,
            email_verified=True,
        )
        self.it2 = User.objects.create_user(
            username="ut_it2",
            institutional_id="IT-STF-02",
            email="it2@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.IT_STAFF,
            email_verified=True,
        )
        self.util1 = User.objects.create_user(
            username="ut_util1",
            institutional_id="UTL-STF-01",
            email="util1@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.UTILITY_STAFF,
            email_verified=True,
        )
        self.manager = User.objects.create_user(
            username="ut_mgr",
            institutional_id="MGT-OFF-09",
            email="mgr@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.MANAGEMENT_OFFICER,
            email_verified=True,
        )

    def test_tc_ut_001_submit_ticket_with_valid_and_invalid_attachment(self):
        self.client.force_login(self.stu)

        # Invalid attachment (.bat) must be rejected
        bad_upload = SimpleUploadedFile("script.bat", b"echo bad", content_type="text/plain")
        self.client.post(
            reverse("facilities:submit_ticket"),
            {
                "issue_type": "EQUIPMENT",
                "category": "Projector",
                "location": "Room 501",
                "description": "No signal",
                "attachment": bad_upload,
            },
        )
        self.assertEqual(FacilityTicket.objects.count(), 0)

        # Valid JPG attachment succeeds
        photo = SimpleUploadedFile("fault.jpg", b"\xff\xd8\xff\xe0validjpeg", content_type="image/jpeg")
        resp = self.client.post(
            reverse("facilities:submit_ticket"),
            {
                "issue_type": "EQUIPMENT",
                "category": "Projector",
                "location": "Room 501",
                "description": "HDMI cable damaged",
                "attachment": photo,
            },
        )
        self.assertEqual(resp.status_code, 302)
        ticket = FacilityTicket.objects.get()
        self.assertEqual(ticket.status, FacilityTicket.Status.SUBMITTED)
        self.assertTrue(bool(ticket.attachment))
        self.assertEqual(ticket.transitions.count(), 1)

    def test_tc_ut_002_accept_reject_assignment_and_resolve_requires_note(self):
        ticket = FacilityTicket.objects.create(
            reporter=self.stu,
            issue_type=FacilityTicket.IssueType.EQUIPMENT,
            category="Router",
            location="Lab 402",
            description="Packet loss",
            status=FacilityTicket.Status.ASSIGNED,
            assigned_to=self.it1,
        )

        # Rejecting assignment clears assigned_to & returns to UNDER_REVIEW
        self.client.force_login(self.it1)
        self.client.post(
            reverse("facilities:respond_assignment", args=[ticket.id]),
            {"decision": "reject", "note": "Currently handling server outage in Building B"},
        )
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to)
        self.assertEqual(ticket.status, FacilityTicket.Status.UNDER_REVIEW)

        # Management reassigns to it1 -> it1 accepts -> IN_PROGRESS
        self.client.force_login(self.manager)
        self.client.post(
            reverse("facilities:update_ticket", args=[ticket.id]),
            {
                "status": "ASSIGNED",
                "priority": "HIGH",
                "assigned_to_id": str(self.it1.id),
                "note": "Reassigned after outage cleared",
            },
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, FacilityTicket.Status.ASSIGNED)

        self.client.force_login(self.it1)
        self.client.post(
            reverse("facilities:respond_assignment", args=[ticket.id]),
            {"decision": "accept"},
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, FacilityTicket.Status.IN_PROGRESS)

        # Resolving WITHOUT a maintenance note is blocked
        self.client.post(
            reverse("facilities:update_ticket", args=[ticket.id]),
            {"status": "RESOLVED", "priority": "HIGH", "note": ""},
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, FacilityTicket.Status.IN_PROGRESS)

        # Resolving WITH documented note succeeds & notifies student
        self.client.post(
            reverse("facilities:update_ticket", args=[ticket.id]),
            {
                "status": "RESOLVED",
                "priority": "HIGH",
                "note": "Replaced faulty patch cord and verified gigabit link.",
            },
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, FacilityTicket.Status.RESOLVED)
        self.assertIn("Replaced faulty patch cord", ticket.resolution_notes)
        self.assertTrue(
            Notification.objects.filter(recipient=self.stu, module="facilities").exists()
        )

    def test_tc_ut_003_wrong_team_and_non_assignee_updates_denied_403(self):
        eq_ticket = FacilityTicket.objects.create(
            reporter=self.stu,
            issue_type=FacilityTicket.IssueType.EQUIPMENT,
            category="Switch",
            location="Server Closet",
            description="Port 12 dead",
            status=FacilityTicket.Status.IN_PROGRESS,
            assigned_to=self.it1,
        )

        # Utility Staff attempting to update an EQUIPMENT ticket -> 403
        self.client.force_login(self.util1)
        wrong_team_resp = self.client.post(
            reverse("facilities:update_ticket", args=[eq_ticket.id]),
            {"status": "RESOLVED", "note": "Wrong team attempt"},
        )
        self.assertEqual(wrong_team_resp.status_code, 403)

        # Another IT Staff member (it2) attempting to update ticket assigned to it1 -> 403 (UT-04 Alt 1.a)
        self.client.force_login(self.it2)
        non_assignee_resp = self.client.post(
            reverse("facilities:update_ticket", args=[eq_ticket.id]),
            {"status": "RESOLVED", "note": "Hijack attempt"},
        )
        self.assertEqual(non_assignee_resp.status_code, 403)

    def test_tc_ut_004_and_005_escalation_student_clarification_and_reopen_loop(self):
        fac_ticket = FacilityTicket.objects.create(
            reporter=self.stu,
            issue_type=FacilityTicket.IssueType.FACILITY,
            category="Plumbing / AC",
            location="Floor 3 Washroom",
            description="Water leak under sink",
            status=FacilityTicket.Status.IN_PROGRESS,
            assigned_to=self.util1,
        )

        # Utility staff requests clarification (NEEDS_INFO)
        self.client.force_login(self.util1)
        self.client.post(
            reverse("facilities:update_ticket", args=[fac_ticket.id]),
            {"status": "NEEDS_INFO", "priority": "MEDIUM", "note": "Which washroom wing (East or West)?"},
        )
        fac_ticket.refresh_from_db()
        self.assertEqual(fac_ticket.status, FacilityTicket.Status.NEEDS_INFO)

        # Student replies with clarification -> returns to IN_PROGRESS
        self.client.force_login(self.stu)
        self.client.post(
            reverse("facilities:update_ticket", args=[fac_ticket.id]),
            {"status": "CLARIFY", "note": "West Wing washroom, sink #2"},
        )
        fac_ticket.refresh_from_db()
        self.assertEqual(fac_ticket.status, FacilityTicket.Status.IN_PROGRESS)

        # Staff escalates to specialist (TC-UT-004), then resolves
        self.client.force_login(self.util1)
        self.client.post(
            reverse("facilities:update_ticket", args=[fac_ticket.id]),
            {"status": "ESCALATED", "priority": "HIGH", "note": "Escalated to main campus plumber"},
        )
        fac_ticket.refresh_from_db()
        self.assertEqual(fac_ticket.status, FacilityTicket.Status.ESCALATED)

        self.client.post(
            reverse("facilities:update_ticket", args=[fac_ticket.id]),
            {"status": "RESOLVED", "priority": "HIGH", "note": "Replaced valve seal and tested."},
        )
        fac_ticket.refresh_from_db()
        self.assertEqual(fac_ticket.status, FacilityTicket.Status.RESOLVED)

        # Student reopens recurring fault -> increments reopen_count (TC-UT-005)
        self.client.force_login(self.stu)
        self.client.post(
            reverse("facilities:update_ticket", args=[fac_ticket.id]),
            {"status": "REOPENED", "note": "Drip resumed after 1 hour"},
        )
        fac_ticket.refresh_from_db()
        self.assertEqual(fac_ticket.status, FacilityTicket.Status.REOPENED)
        self.assertEqual(fac_ticket.reopen_count, 1)
        self.assertGreaterEqual(TicketTransition.objects.filter(ticket=fac_ticket).count(), 4)
