from __future__ import annotations

import json
import re
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core import mail
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import (
    AuditEvent,
    OperationalRole,
    SystemPolicy,
    TechnicalIncident,
    User,
    log_audit,
)
from apps.accounts.views import PENDING_REG_SESSION_KEY


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class StudentRegistrationAndOTPTests(TestCase):
    def _register_payload(self, **overrides):
        data = {
            "full_name": "Md Alamin",
            "student_id": "123-12-134",
            "email": "alamin@diu.edu.bd",
            "password": "CampusStrong#2026",
            "confirm_password": "CampusStrong#2026",
        }
        data.update(overrides)
        return data

    def _extract_otp_from_outbox(self, index: int = -1) -> str:
        body = mail.outbox[index].body
        match = re.search(r"\b(\d{6})\b", body)
        self.assertIsNotNone(match, f"Expected 6-digit OTP in email body: {body}")
        return match.group(1)

    def test_valid_registration_sends_otp_without_creating_db_user_yet(self):
        response = self.client.post(reverse("accounts:register"), self._register_payload())
        self.assertRedirects(response, reverse("accounts:verify_otp"))

        # Must NOT exist in DB until OTP is verified
        self.assertFalse(User.objects.filter(institutional_id="123-12-134").exists())
        self.assertFalse(User.objects.filter(email="alamin@diu.edu.bd").exists())

        pending = self.client.session.get(PENDING_REG_SESSION_KEY)
        self.assertIsNotNone(pending)
        self.assertNotEqual(pending["password_hash"], "CampusStrong#2026")

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["alamin@diu.edu.bd"])
        raw_otp = self._extract_otp_from_outbox()
        self.assertNotEqual(pending["otp_hash"], raw_otp)

    def test_can_reregister_same_id_and_email_if_previous_otp_was_not_verified(self):
        self.client.post(reverse("accounts:register"), self._register_payload())
        self.assertFalse(User.objects.filter(institutional_id="123-12-134").exists())

        # Start fresh (e.g. closed browser or never got OTP) — must NOT block as duplicate
        self.client.session.flush()
        second_resp = self.client.post(reverse("accounts:register"), self._register_payload())
        self.assertRedirects(second_resp, reverse("accounts:verify_otp"))
        self.assertEqual(len(mail.outbox), 2)

    def test_login_fails_before_otp_verification(self):
        self.client.post(reverse("accounts:register"), self._register_payload())
        login_resp = self.client.post(
            reverse("accounts:login"),
            {"username": "123-12-134", "password": "CampusStrong#2026"},
        )
        self.assertEqual(login_resp.status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_rejects_invalid_student_id_formats(self):
        invalid_ids = ["12312134", "12-12-134", "123-12-1345", "abc-12-134", "123-12-13"]
        for bad_id in invalid_ids:
            mail.outbox.clear()
            response = self.client.post(
                reverse("accounts:register"),
                self._register_payload(student_id=bad_id),
            )
            self.assertEqual(response.status_code, 200)
            self.assertFalse(User.objects.filter(institutional_id=bad_id).exists())
            self.assertEqual(len(mail.outbox), 0)

    def test_rejects_non_diu_or_spoofed_email_domains(self):
        bad_emails = [
            "student@gmail.com",
            "student@diu.edu.bd.evil.com",
            "student@sub.diu.edu.bd",
            "student@diu.edu",
        ]
        for bad_email in bad_emails:
            response = self.client.post(
                reverse("accounts:register"),
                self._register_payload(email=bad_email),
            )
            self.assertEqual(response.status_code, 200)
            self.assertFalse(User.objects.filter(email=bad_email).exists())

    def test_rejects_password_mismatch_and_weak_passwords(self):
        mismatch_resp = self.client.post(
            reverse("accounts:register"),
            self._register_payload(confirm_password="DifferentPassword#99"),
        )
        self.assertEqual(mismatch_resp.status_code, 200)
        self.assertNotIn(PENDING_REG_SESSION_KEY, self.client.session)

        weak_resp = self.client.post(
            reverse("accounts:register"),
            self._register_payload(password="12345678", confirm_password="12345678"),
        )
        self.assertEqual(weak_resp.status_code, 200)
        self.assertNotIn(PENDING_REG_SESSION_KEY, self.client.session)

    def test_otp_verification_creates_active_user_and_allows_id_login(self):
        self.client.post(reverse("accounts:register"), self._register_payload())
        self.assertFalse(User.objects.filter(institutional_id="123-12-134").exists())
        raw_otp = self._extract_otp_from_outbox()

        verify_resp = self.client.post(reverse("accounts:verify_otp"), {"otp_code": raw_otp})
        self.assertRedirects(verify_resp, reverse("accounts:login"))

        user = User.objects.get(institutional_id="123-12-134")
        self.assertEqual(user.username, "123-12-134")
        self.assertEqual(user.first_name, "Md Alamin")
        self.assertEqual(user.email, "alamin@diu.edu.bd")
        self.assertEqual(user.role, OperationalRole.STUDENT)
        self.assertTrue(user.is_active)
        self.assertTrue(user.email_verified)
        self.assertNotIn(PENDING_REG_SESSION_KEY, self.client.session)

        login_resp = self.client.post(
            reverse("accounts:login"),
            {"username": "123-12-134", "password": "CampusStrong#2026"},
        )
        self.assertRedirects(login_resp, reverse("dashboards:home"))
        self.assertIn("_auth_user_id", self.client.session)

    def test_rejects_duplicate_student_id_and_email_after_verification(self):
        self.client.post(reverse("accounts:register"), self._register_payload())
        raw_otp = self._extract_otp_from_outbox()
        self.client.post(reverse("accounts:verify_otp"), {"otp_code": raw_otp})

        dup_id_resp = self.client.post(
            reverse("accounts:register"),
            self._register_payload(email="other@diu.edu.bd"),
        )
        self.assertEqual(dup_id_resp.status_code, 200)
        self.assertEqual(User.objects.filter(institutional_id="123-12-134").count(), 1)

        dup_email_resp = self.client.post(
            reverse("accounts:register"),
            self._register_payload(student_id="222-33-444"),
        )
        self.assertEqual(dup_email_resp.status_code, 200)
        self.assertFalse(User.objects.filter(institutional_id="222-33-444").exists())

    def test_wrong_otp_locks_after_max_attempts_and_expired_otp_rejected(self):
        self.client.post(reverse("accounts:register"), self._register_payload())
        raw_otp = self._extract_otp_from_outbox()
        wrong_otp = "000000" if raw_otp != "000000" else "999999"

        for _ in range(5):
            resp = self.client.post(reverse("accounts:verify_otp"), {"otp_code": wrong_otp})
            self.assertEqual(resp.status_code, 200)

        pending = self.client.session[PENDING_REG_SESSION_KEY]
        self.assertEqual(pending["otp_attempts"], 5)

        # Even the correct OTP must fail once locked, and NO DB user is created
        locked_resp = self.client.post(reverse("accounts:verify_otp"), {"otp_code": raw_otp})
        self.assertEqual(locked_resp.status_code, 200)
        self.assertFalse(User.objects.filter(institutional_id="123-12-134").exists())

        # Expired OTP check
        session = self.client.session
        pending = session[PENDING_REG_SESSION_KEY]
        pending["otp_attempts"] = 0
        pending["otp_expires_at"] = (timezone.now() - timedelta(minutes=1)).isoformat()
        session[PENDING_REG_SESSION_KEY] = pending
        session.save()

        expired_resp = self.client.post(reverse("accounts:verify_otp"), {"otp_code": raw_otp})
        self.assertEqual(expired_resp.status_code, 200)
        self.assertFalse(User.objects.filter(institutional_id="123-12-134").exists())

    def test_resend_otp_enforces_cooldown_and_invalidates_old_code(self):
        self.client.post(reverse("accounts:register"), self._register_payload())
        first_otp = self._extract_otp_from_outbox(0)

        # Immediate resend blocked by 60s cooldown
        cooldown_resp = self.client.post(
            reverse("accounts:resend_otp"),
            {"purpose": "REGISTRATION"},
        )
        self.assertRedirects(cooldown_resp, reverse("accounts:verify_otp"))
        self.assertEqual(len(mail.outbox), 1)

        # Backdate otp_created_at beyond cooldown window
        session = self.client.session
        pending = session[PENDING_REG_SESSION_KEY]
        pending["otp_created_at"] = (timezone.now() - timedelta(seconds=65)).isoformat()
        session[PENDING_REG_SESSION_KEY] = pending
        session.save()

        resend_resp = self.client.post(
            reverse("accounts:resend_otp"),
            {"purpose": "REGISTRATION"},
        )
        self.assertRedirects(resend_resp, reverse("accounts:verify_otp"))
        self.assertEqual(len(mail.outbox), 2)
        second_otp = self._extract_otp_from_outbox(1)

        # Old OTP must no longer work
        if first_otp != second_otp:
            old_try = self.client.post(reverse("accounts:verify_otp"), {"otp_code": first_otp})
            self.assertEqual(old_try.status_code, 200)
            self.assertFalse(User.objects.filter(institutional_id="123-12-134").exists())

        # New OTP creates and activates account
        verify_resp = self.client.post(reverse("accounts:verify_otp"), {"otp_code": second_otp})
        self.assertRedirects(verify_resp, reverse("accounts:login"))
        self.assertTrue(User.objects.filter(institutional_id="123-12-134", is_active=True).exists())

    def test_forgot_and_reset_password_via_otp(self):
        User.objects.create_user(
            username="123-12-134",
            institutional_id="123-12-134",
            first_name="Md Alamin",
            email="alamin@diu.edu.bd",
            password="OldPassword#2026",
            role=OperationalRole.STUDENT,
            is_active=True,
            email_verified=True,
        )

        forgot_resp = self.client.post(
            reverse("accounts:forgot_password"),
            {"identifier": "123-12-134"},
        )
        self.assertRedirects(forgot_resp, reverse("accounts:reset_password"))
        self.assertEqual(len(mail.outbox), 1)
        reset_otp = self._extract_otp_from_outbox()

        reset_resp = self.client.post(
            reverse("accounts:reset_password"),
            {
                "otp_code": reset_otp,
                "new_password": "NewStrongPassword#2026",
                "confirm_password": "NewStrongPassword#2026",
            },
        )
        self.assertRedirects(reset_resp, reverse("accounts:login"))

        login_resp = self.client.post(
            reverse("accounts:login"),
            {"username": "123-12-134", "password": "NewStrongPassword#2026"},
        )
        self.assertRedirects(login_resp, reverse("dashboards:home"))

    def test_existing_staff_username_login_still_works(self):
        User.objects.create_user(
            username="sysadmin",
            institutional_id="ADM-SYS-01",
            email="sysadmin@campushub.prototype.local",
            password="CampusHub@2026",
            role=OperationalRole.SYSTEM_ADMIN,
            is_active=True,
            email_verified=True,
        )
        resp = self.client.post(
            reverse("accounts:login"),
            {"username": "sysadmin", "password": "CampusHub@2026"},
        )
        self.assertRedirects(resp, reverse("dashboards:home"))

    def test_login_page_hides_demo_roles_and_password(self):
        resp = self.client.get(reverse("accounts:login"))
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, "Demo Roles")
        self.assertNotContains(resp, "Quick Demo Access")
        self.assertNotContains(resp, "CampusHub@2026")

    @override_settings(
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
        BREVO_API_KEY="xkeysib-test-key",
        DEFAULT_FROM_EMAIL="CampusHub <dhaka7972@gmail.com>",
    )
    def test_brevo_http_api_used_when_brevo_key_configured(self):
        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_cm = MagicMock()
        mock_cm.__enter__.return_value = mock_resp
        mock_cm.__exit__.return_value = False

        with patch("urllib.request.urlopen", return_value=mock_cm) as mock_urlopen:
            resp = self.client.post(reverse("accounts:register"), self._register_payload())
            self.assertRedirects(resp, reverse("accounts:verify_otp"))
            self.assertTrue(mock_urlopen.called)
            req = mock_urlopen.call_args.args[0]
            self.assertEqual(req.full_url, "https://api.brevo.com/v3/smtp/email")
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["sender"]["email"], "dhaka7972@gmail.com")
            self.assertEqual(body["to"], [{"email": "alamin@diu.edu.bd"}])


class AdminGovernanceAndSecurityTests(TestCase):
    """Covers TC-ADM-001, ADM-01, ADM-02, OPS-01/02, and NFR-SEC-03 AuditEvent immutability."""

    def setUp(self) -> None:
        self.sysadmin = User.objects.create_user(
            username="adm_main",
            institutional_id="ADM-001",
            email="adm001@diu.edu.bd",
            password="CampusStrong#2026",
            role=OperationalRole.SYSTEM_ADMIN,
            is_active=True,
            email_verified=True,
        )
        self.student = User.objects.create_user(
            username="stu_rbac",
            institutional_id="901-11-901",
            email="stu901@diu.edu.bd",
            password="CampusStrong#2026",
            role=OperationalRole.STUDENT,
            is_active=True,
            email_verified=True,
        )
        self.lib_supervisor = User.objects.create_user(
            username="sup_rbac",
            institutional_id="LIB-SUP-50",
            email="sup50@diu.edu.bd",
            password="CampusStrong#2026",
            role=OperationalRole.LIBRARY_SUPERVISOR,
            is_active=True,
            email_verified=True,
        )
        self.it_staff = User.objects.create_user(
            username="it_ops",
            institutional_id="IT-OPS-01",
            email="itops@diu.edu.bd",
            password="CampusStrong#2026",
            role=OperationalRole.IT_STAFF,
            is_active=True,
            email_verified=True,
        )

    def test_exact_nine_operational_roles_and_no_faculty_role(self):
        role_codes = [code for code, _ in OperationalRole.choices]
        self.assertEqual(len(role_codes), 9)
        self.assertNotIn("FACULTY", role_codes)

    def test_tc_adm_001_student_denied_admin_staff_ops_and_export_endpoints(self):
        self.client.force_login(self.student)
        protected_get_urls = [
            reverse("accounts:admin_users"),
            reverse("accounts:policy_config"),
            reverse("accounts:ops_health"),
            reverse("accounts:ops_backup_export"),
            reverse("dashboards:export_csv", args=["audit-logs"]),
        ]
        for url in protected_get_urls:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 403, f"Expected 403 for student on {url}")

        # Student can view ML forecast (200) for study planning, but CANNOT trigger retraining (403)
        self.assertEqual(self.client.get(reverse("forecasting:index")).status_code, 200)
        self.assertEqual(self.client.post(reverse("forecasting:generate")).status_code, 403)

    def test_admin_account_provisioning_and_last_admin_lockout_guard(self):
        self.client.force_login(self.sysadmin)

        # Provision a new Library Staff user (FR-ADM-01 / ADM-01)
        create_resp = self.client.post(
            reverse("accounts:admin_create_user"),
            {
                "institutional_id": "LIB-STF-22",
                "username": "libstaff22",
                "full_name": "Rima Akter",
                "email": "rima.lib@diu.edu.bd",
                "role": OperationalRole.LIBRARY_STAFF,
                "password": "StrongStaffPassword#2026",
                "reason": "New semester library staffing",
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        created_user = User.objects.get(institutional_id="LIB-STF-22")
        self.assertEqual(created_user.role, OperationalRole.LIBRARY_STAFF)
        self.assertTrue(
            AuditEvent.objects.filter(
                action="ACCOUNT_CREATED", target_id=str(created_user.id)
            ).exists()
        )

        # Attempting to demote or disable the ONLY active System Admin MUST be blocked
        self.client.post(
            reverse("accounts:admin_users"),
            {
                "user_id": str(self.sysadmin.id),
                "role": OperationalRole.STUDENT,
                "reason": "Accidental self-demotion",
            },
        )
        self.sysadmin.refresh_from_db()
        self.assertEqual(self.sysadmin.role, OperationalRole.SYSTEM_ADMIN)
        self.assertTrue(self.sysadmin.is_active)

    def test_adm_02_delegated_policy_scope_enforced(self):
        # Library Supervisor can update library booking policy
        self.client.force_login(self.lib_supervisor)
        ok_resp = self.client.post(
            reverse("accounts:policy_config"),
            {
                "scope": "library",
                "max_consecutive_sessions": 3,
                "checkin_grace_minutes": 20,
                "invite_expiry_minutes": 45,
                "max_daily_cancellations": 3,
                "reason": "Exam week extended study sessions",
            },
        )
        self.assertEqual(ok_resp.status_code, 302)
        self.assertTrue(AuditEvent.objects.filter(action="BOOKING_POLICY_UPDATED").exists())

        # Library Supervisor attempting to edit system-wide settings MUST get 403 (ADM-02 Alt 1.a)
        forbidden_resp = self.client.post(
            reverse("accounts:policy_config"),
            {
                "scope": "system",
                "max_attachment_mb": 10,
                "audit_retention_days": 365,
                "notification_retention_days": 90,
                "forecast_horizon_days": 5,
                "reason": "Unauthorized scope attempt",
            },
        )
        self.assertEqual(forbidden_resp.status_code, 403)

        # System Admin CAN update system policy
        self.client.force_login(self.sysadmin)
        sys_resp = self.client.post(
            reverse("accounts:policy_config"),
            {
                "scope": "system",
                "max_attachment_mb": 8,
                "audit_retention_days": 730,
                "notification_retention_days": 120,
                "forecast_horizon_days": 4,
                "system_notice": "Scheduled Sunday maintenance window",
                "reason": "Updated governance retention",
            },
        )
        self.assertEqual(sys_resp.status_code, 302)
        self.assertEqual(SystemPolicy.get_active().max_attachment_mb, 8)

    def test_nfr_sec_03_audit_event_immutability(self):
        ev = log_audit(
            actor=self.sysadmin,
            module="accounts",
            action="TEST_EVENT",
            target_type="User",
            target_id=self.sysadmin.id,
        )
        ev.reason = "Tampered reason"
        with self.assertRaises(PermissionDenied):
            ev.save()
        with self.assertRaises(PermissionDenied):
            ev.delete()

    def test_ops_01_and_02_it_health_incidents_and_json_backup(self):
        self.client.force_login(self.it_staff)
        health_page = self.client.get(reverse("accounts:ops_health"))
        self.assertEqual(health_page.status_code, 200)

        # Open security-flagged technical incident
        self.client.post(
            reverse("accounts:ops_incident_create"),
            {
                "title": "Repeated failed login burst from lab subnet",
                "affected_module": "accounts",
                "severity": "HIGH",
                "diagnosis_notes": "Rate spike observed",
                "is_security_related": "on",
            },
        )
        inc = TechnicalIncident.objects.get()
        self.assertEqual(inc.status, TechnicalIncident.Status.ESCALATED_SECURITY)

        # Export JSON operational backup snapshot (OPS-02)
        backup_resp = self.client.get(reverse("accounts:ops_backup_export"))
        self.assertEqual(backup_resp.status_code, 200)
        self.assertEqual(backup_resp["Content-Type"], "application/json")
        self.assertTrue(AuditEvent.objects.filter(action="SYSTEM_BACKUP_EXPORTED").exists())
