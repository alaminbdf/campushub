from __future__ import annotations

import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import AuditEvent, Notification, OperationalRole, User
from apps.lost_found.models import (
    ItemHandover,
    LostFoundReport,
    LostFoundTransition,
    OwnershipClaim,
    PotentialMatch,
)


@override_settings(MEDIA_ROOT=tempfile.gettempdir())
class LostFoundSRSTestSuite(TestCase):
    """Covers SRS Section 35 Lost & Found test cases TC-LF-001 through TC-LF-005."""

    def setUp(self) -> None:
        self.stu1 = User.objects.create_user(
            username="lf_stu1",
            institutional_id="201-11-201",
            email="lfstu1@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        self.stu2 = User.objects.create_user(
            username="lf_stu2",
            institutional_id="202-11-202",
            email="lfstu2@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        self.reviewer = User.objects.create_user(
            username="lf_rev",
            institutional_id="LF-REV-10",
            email="lfrev@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.LF_REVIEWER,
            email_verified=True,
        )
        self.sec1 = User.objects.create_user(
            username="lf_sec1",
            institutional_id="SEC-OFF-10",
            email="lfsec1@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.SECURITY_OFFICER,
            email_verified=True,
        )
        self.sec2 = User.objects.create_user(
            username="lf_sec2",
            institutional_id="SEC-OFF-11",
            email="lfsec2@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.SECURITY_OFFICER,
            email_verified=True,
        )

    def test_tc_lf_001_report_intake_clarification_resubmit_withdraw_and_automatch(self):
        self.client.force_login(self.stu1)
        valid_pdf = SimpleUploadedFile(
            "receipt.pdf", b"%PDF-1.4 sample receipt bytes", content_type="application/pdf"
        )
        self.client.post(
            reverse("lost_found:submit_report"),
            {
                "report_type": "LOST",
                "item_category": "Electronics",
                "public_summary": "Black wireless earbuds case lost near Room 302",
                "private_details": "Serial SN-99881 with tiny blue sticker inside lid",
                "location": "Academic Building Room 302",
                "attachment": valid_pdf,
            },
        )
        lost_rep = LostFoundReport.objects.get(reporter=self.stu1)
        self.assertEqual(lost_rep.status, LostFoundReport.Status.SUBMITTED)

        # Reviewer requests clarification -> NEEDS_INFO
        self.client.force_login(self.reviewer)
        self.client.post(
            reverse("lost_found:review_report", args=[lost_rep.id]),
            {"status": "NEEDS_INFO", "reviewer_note": "Please confirm brand and approximate hour."},
        )
        lost_rep.refresh_from_db()
        self.assertEqual(lost_rep.status, LostFoundReport.Status.NEEDS_INFO)
        self.assertTrue(
            Notification.objects.filter(recipient=self.stu1, module="lost_found").exists()
        )

        # Student updates & resubmits -> returns to SUBMITTED
        self.client.force_login(self.stu1)
        self.client.post(
            reverse("lost_found:resubmit_report", args=[lost_rep.id]),
            {
                "public_summary": "Black Sony earbuds case lost near Room 302 at 11am",
                "private_details": lost_rep.private_details,
                "location": "Academic Building Room 302",
                "clarification_note": "Added brand and time",
            },
        )
        lost_rep.refresh_from_db()
        self.assertEqual(lost_rep.status, LostFoundReport.Status.SUBMITTED)

        # Stu2 submits matching FOUND report -> auto-suggests unverified PotentialMatch
        self.client.force_login(self.stu2)
        self.client.post(
            reverse("lost_found:submit_report"),
            {
                "report_type": "FOUND",
                "item_category": "Electronics",
                "public_summary": "Black Sony earbuds case found near Room 302",
                "private_details": "Serial SN-99881 inside lid",
                "location": "Academic Building Room 302",
            },
        )
        match = PotentialMatch.objects.filter(lost_report=lost_rep).first()
        self.assertIsNotNone(match)
        self.assertFalse(match.is_verified_ownership)

        # Reviewer search/filter queue works
        self.client.force_login(self.reviewer)
        search_resp = self.client.get(reverse("lost_found:index"), {"q": "earbuds", "report_type": "LOST"})
        self.assertEqual(search_resp.status_code, 200)
        self.assertContains(search_resp, "Sony earbuds")

        # Student can withdraw own unresolved report
        self.client.force_login(self.stu1)
        self.client.post(
            reverse("lost_found:withdraw_report", args=[lost_rep.id]),
            {"reason": "Found it in my backpack"},
        )
        lost_rep.refresh_from_db()
        self.assertEqual(lost_rep.status, LostFoundReport.Status.WITHDRAWN)
        self.assertGreaterEqual(LostFoundTransition.objects.filter(report=lost_rep).count(), 3)

    def test_tc_lf_002_and_004_unverified_match_cannot_bypass_claim_and_handover_gate(self):
        lost_rep = LostFoundReport.objects.create(
            reporter=self.stu1,
            report_type=LostFoundReport.ReportType.LOST,
            item_category="Electronics",
            public_summary="Lost Casio calculator",
            private_details="Initials SA",
            location="Library Floor 2",
            status=LostFoundReport.Status.ACTIVE,
        )
        found_rep = LostFoundReport.objects.create(
            reporter=self.stu2,
            report_type=LostFoundReport.ReportType.FOUND,
            item_category="Electronics",
            public_summary="Found Casio calculator",
            private_details="Initials SA",
            location="Library Floor 2",
            status=LostFoundReport.Status.ACTIVE,
        )
        pm = PotentialMatch.objects.create(
            lost_report=lost_rep,
            found_report=found_rep,
            rationale="Matching calculator lead",
        )
        self.assertFalse(pm.is_verified_ownership)

        # Claim submitted in PENDING state -> attempting handover BEFORE verification MUST fail (BR-LF-03)
        claim = OwnershipClaim.objects.create(
            found_report=found_rep,
            claimant=self.stu1,
            evidence_description="Initials SA scratched on back",
        )
        self.client.force_login(self.reviewer)
        premature = self.client.post(
            reverse("lost_found:record_handover", args=[claim.id]),
            {"verification_note": "Premature attempt"},
        )
        self.assertEqual(premature.status_code, 302)
        found_rep.refresh_from_db()
        self.assertNotEqual(found_rep.status, LostFoundReport.Status.CLOSED_RETURNED)
        self.assertFalse(ItemHandover.objects.filter(claim=claim).exists())

        # Verify claim -> then record handover -> closes case as CLOSED_RETURNED
        self.client.post(
            reverse("lost_found:decide_claim", args=[claim.id]),
            {"decision": "verify", "reason": "Serial/initials verified against restricted details"},
        )
        claim.refresh_from_db()
        self.assertEqual(claim.status, OwnershipClaim.ClaimStatus.VERIFIED)

        self.client.post(
            reverse("lost_found:record_handover", args=[claim.id]),
            {"verification_note": "Checked DIU ID card 201-11-201 at service counter"},
        )
        claim.refresh_from_db()
        found_rep.refresh_from_db()
        self.assertEqual(claim.status, OwnershipClaim.ClaimStatus.HANDED_OVER)
        self.assertEqual(found_rep.status, LostFoundReport.Status.CLOSED_RETURNED)
        self.assertTrue(ItemHandover.objects.filter(claim=claim).exists())
        self.assertTrue(
            AuditEvent.objects.filter(action="ITEM_HANDOVER_RECORDED_AND_CLOSED").exists()
        )

    def test_tc_lf_003_insufficient_evidence_loop_and_attachment_validation(self):
        found_rep = LostFoundReport.objects.create(
            reporter=self.stu2,
            report_type=LostFoundReport.ReportType.FOUND,
            item_category="Bag",
            public_summary="Black laptop sleeve",
            private_details="Contains red keychain inside pocket",
            location="Cafeteria",
            status=LostFoundReport.Status.ACTIVE,
        )
        # Reject disallowed executable file upload
        self.client.force_login(self.stu1)
        bad_file = SimpleUploadedFile(
            "malware.exe", b"MZ-bad-payload", content_type="application/octet-stream"
        )
        self.client.post(
            reverse("lost_found:submit_claim"),
            {
                "found_report_id": str(found_rep.id),
                "evidence_description": "It is black",
                "evidence_file": bad_file,
            },
        )
        self.assertFalse(OwnershipClaim.objects.filter(found_report=found_rep).exists())

        # Valid claim submission -> Reviewer marks NEEDS_EVIDENCE -> Student resubmits proof -> PENDING
        good_img = SimpleUploadedFile("proof.png", b"\x89PNG\r\n\x1a\nvalid", content_type="image/png")
        self.client.post(
            reverse("lost_found:submit_claim"),
            {
                "found_report_id": str(found_rep.id),
                "evidence_description": "Black sleeve",
                "evidence_file": good_img,
            },
        )
        claim = OwnershipClaim.objects.get(found_report=found_rep)

        self.client.force_login(self.reviewer)
        self.client.post(
            reverse("lost_found:decide_claim", args=[claim.id]),
            {"decision": "needs_evidence", "reason": "Describe item inside front pocket"},
        )
        claim.refresh_from_db()
        self.assertEqual(claim.status, OwnershipClaim.ClaimStatus.NEEDS_EVIDENCE)

        self.client.force_login(self.stu1)
        self.client.post(
            reverse("lost_found:resubmit_claim", args=[claim.id]),
            {"additional_evidence": "Has a red metal keychain inside the front pocket"},
        )
        claim.refresh_from_db()
        self.assertEqual(claim.status, OwnershipClaim.ClaimStatus.PENDING)
        self.assertIn("red metal keychain", claim.evidence_description)

    def test_tc_lf_005_private_details_and_security_officer_scope_enforced(self):
        found_rep = LostFoundReport.objects.create(
            reporter=self.stu2,
            report_type=LostFoundReport.ReportType.FOUND,
            item_category="Wallet",
            public_summary="Brown leather wallet found",
            private_details="TOP-SECRET-SERIAL-7741",
            location="Gate 1",
            status=LostFoundReport.Status.ACTIVE,
        )
        proof = SimpleUploadedFile("id_proof.pdf", b"%PDF-1.4 proof", content_type="application/pdf")
        claim = OwnershipClaim.objects.create(
            found_report=found_rep,
            claimant=self.stu1,
            evidence_description="Contains my library card",
            evidence_file=proof,
        )

        # Student browsing /lost-found/ NEVER sees private_details (FR-LF-12)
        self.client.force_login(self.stu1)
        stu_page = self.client.get(reverse("lost_found:index"))
        self.assertNotContains(stu_page, "TOP-SECRET-SERIAL-7741")

        # Another student (stu2) attempting to download stu1's claim evidence gets 403
        self.client.force_login(self.stu2)
        unauth_dl = self.client.get(reverse("lost_found:claim_evidence", args=[claim.id]))
        self.assertEqual(unauth_dl.status_code, 403)

        # Escalate to sec1 -> sec1 sees it, unassigned sec2 does NOT see it and gets 403 on decide/evidence
        claim.status = OwnershipClaim.ClaimStatus.ESCALATED
        claim.assigned_security_officer = self.sec1
        claim.save()

        self.client.force_login(self.sec2)
        sec2_page = self.client.get(reverse("lost_found:index"))
        self.assertNotContains(sec2_page, "Brown leather wallet found")
        sec2_decide = self.client.post(
            reverse("lost_found:decide_claim", args=[claim.id]),
            {"decision": "verify", "reason": "Unauthorized officer"},
        )
        self.assertEqual(sec2_decide.status_code, 403)
        sec2_dl = self.client.get(reverse("lost_found:claim_evidence", args=[claim.id]))
        self.assertEqual(sec2_dl.status_code, 403)

        # Assigned sec1 CAN view and verify the escalated case
        self.client.force_login(self.sec1)
        sec1_dl = self.client.get(reverse("lost_found:claim_evidence", args=[claim.id]))
        self.assertEqual(sec1_dl.status_code, 200)
        sec1_dl.close()
        sec1_decide = self.client.post(
            reverse("lost_found:decide_claim", args=[claim.id]),
            {"decision": "verify", "reason": "Verified in security office"},
        )
        self.assertEqual(sec1_decide.status_code, 302)
        claim.refresh_from_db()
        self.assertEqual(claim.status, OwnershipClaim.ClaimStatus.VERIFIED)
