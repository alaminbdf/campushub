from __future__ import annotations

import json
import re
from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import OperationalRole, User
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
