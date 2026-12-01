from __future__ import annotations

import json
import logging
import secrets
import urllib.error
import urllib.request
from datetime import timedelta
from email.utils import parseaddr

from django.conf import settings
from django.contrib.auth.hashers import make_password
from django.core.mail import send_mail
from django.utils import timezone

from apps.accounts.models import EmailVerificationOTP, User

logger = logging.getLogger(__name__)


class OTPCooldownError(Exception):
    """Raised when an OTP resend is requested before the cooldown window expires."""

    def __init__(self, remaining_seconds: int) -> None:
        self.remaining_seconds = remaining_seconds
        super().__init__(f"Please wait {remaining_seconds} seconds before requesting another OTP.")


def generate_otp_code() -> str:
    """Return a cryptographically random 6-digit numeric OTP."""
    return f"{secrets.randbelow(1_000_000):06d}"


def _send_otp_email(*, subject: str, message: str, recipient_email: str) -> None:
    """Send OTP via Brevo HTTPS API (for Render free tier) or Django mail backend."""
    brevo_key = getattr(settings, "BREVO_API_KEY", "").strip()
    is_test_locmem = getattr(settings, "EMAIL_BACKEND", "").endswith("locmem.EmailBackend")

    if brevo_key and not is_test_locmem:
        sender_name, sender_email = parseaddr(settings.DEFAULT_FROM_EMAIL)
        if not sender_email:
            sender_email = getattr(settings, "EMAIL_HOST_USER", "") or "no-reply@campushub.local"
        payload = {
            "sender": {"name": sender_name or "CampusHub", "email": sender_email},
            "to": [{"email": recipient_email}],
            "subject": subject,
            "textContent": message,
        }
        req = urllib.request.Request(
            "https://api.brevo.com/v3/smtp/email",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "api-key": brevo_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "CampusHub/1.0",
            },
            method="POST",
        )
        timeout = getattr(settings, "EMAIL_TIMEOUT", 10)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status >= 400:
                    raise RuntimeError(f"Brevo API error: HTTP {resp.status}")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            logger.error("Brevo API HTTP %s: %s", exc.code, err_body)
            raise
        return

    send_mail(
        subject=subject,
        message=message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[recipient_email],
        fail_silently=False,
    )


def send_registration_otp_email(*, full_name: str, student_id: str, email: str) -> str:
    """Generate and email a 6-digit registration OTP without saving a User row yet."""
    raw_code = generate_otp_code()
    expiry_minutes = getattr(settings, "OTP_EXPIRY_MINUTES", 10)
    display_name = full_name or student_id

    message = (
        f"Hello {display_name},\n\n"
        f"Your 6-digit CampusHub OTP code to verify your DIU student account "
        f"(Student ID: {student_id}) is:\n\n"
        f"    {raw_code}\n\n"
        f"This code expires in {expiry_minutes} minutes.\n"
        f"If you did not request this, you can safely ignore this email.\n\n"
        f"— CampusHub Team"
    )

    _send_otp_email(
        subject="CampusHub — Verify Your DIU Email",
        message=message,
        recipient_email=email,
    )
    return raw_code


def issue_otp(
    user: User,
    purpose: str,
    *,
    enforce_cooldown: bool = True,
) -> tuple[EmailVerificationOTP, str]:
    """Create a hashed 6-digit OTP, invalidate older unused codes, and email it."""
    now = timezone.now()
    cooldown_seconds = getattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 60)

    if enforce_cooldown:
        latest = EmailVerificationOTP.objects.filter(user=user, purpose=purpose).first()
        if latest is not None:
            elapsed = (now - latest.created_at).total_seconds()
            if elapsed < cooldown_seconds:
                remaining = max(1, int(cooldown_seconds - elapsed))
                raise OTPCooldownError(remaining)

    # Invalidate any previously active unused OTPs for this user & purpose.
    EmailVerificationOTP.objects.filter(
        user=user, purpose=purpose, used_at__isnull=True
    ).update(used_at=now)

    raw_code = generate_otp_code()
    expiry_minutes = getattr(settings, "OTP_EXPIRY_MINUTES", 10)
    otp = EmailVerificationOTP.objects.create(
        user=user,
        purpose=purpose,
        code_hash=make_password(raw_code),
        expires_at=now + timedelta(minutes=expiry_minutes),
    )

    display_name = user.first_name or user.institutional_id
    if purpose == EmailVerificationOTP.Purpose.PASSWORD_RESET:
        subject = "CampusHub — Password Reset OTP"
        action_line = "reset your CampusHub password"
    else:
        subject = "CampusHub — Verify Your DIU Email"
        action_line = "verify your DIU student account"

    message = (
        f"Hello {display_name},\n\n"
        f"Your 6-digit CampusHub OTP code to {action_line} "
        f"(Student ID: {user.institutional_id}) is:\n\n"
        f"    {raw_code}\n\n"
        f"This code expires in {expiry_minutes} minutes.\n"
        f"If you did not request this, you can safely ignore this email.\n\n"
        f"— CampusHub Team"
    )

    _send_otp_email(
        subject=subject,
        message=message,
        recipient_email=user.email,
    )
    return otp, raw_code
