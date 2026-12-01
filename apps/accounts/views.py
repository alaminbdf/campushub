from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.hashers import check_password, make_password
from django.db.models import Q
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.forms import (
    ForgotPasswordRequestForm,
    ForgotPasswordResetForm,
    OTPVerificationForm,
    StudentRegistrationForm,
)
from apps.accounts.models import (
    AuditEvent,
    EmailVerificationOTP,
    OperationalRole,
    User,
    log_audit,
)
from apps.accounts.otp import OTPCooldownError, issue_otp, send_registration_otp_email
from apps.accounts.permissions import role_required

PENDING_REG_SESSION_KEY = "pending_registration"
RESET_PASSWORD_SESSION_KEY = "reset_password_user_id"
logger = logging.getLogger(__name__)


def _validate_otp_attempt(
    *, user: User, purpose: str, raw_code: str
) -> tuple[EmailVerificationOTP | None, str | None]:
    """Validate the latest unused DB OTP for existing-user flows (password reset)."""
    otp = EmailVerificationOTP.objects.filter(
        user=user, purpose=purpose, used_at__isnull=True
    ).first()
    if otp is None:
        return None, "No active OTP found. Please request a new OTP."
    if otp.is_expired:
        return None, "This OTP has expired. Please click Resend OTP for a fresh code."
    if otp.is_locked:
        return None, "Too many wrong OTP attempts. Please click Resend OTP for a new code."

    if not otp.verify_code(raw_code):
        otp.attempts += 1
        otp.save(update_fields=["attempts"])
        max_attempts = getattr(settings, "OTP_MAX_ATTEMPTS", 5)
        remaining = max(0, max_attempts - otp.attempts)
        if remaining == 0:
            return None, "Incorrect OTP. Maximum attempts reached — please click Resend OTP."
        return None, f"Incorrect OTP. {remaining} attempt(s) remaining."

    return otp, None


def login_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("dashboards:home")

    if request.method == "POST":
        identifier = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")

        matched_user = User.objects.filter(
            Q(institutional_id__iexact=identifier) | Q(username__iexact=identifier)
        ).first()
        login_username = matched_user.username if matched_user else identifier

        user = authenticate(request, username=login_username, password=password)
        if user is not None and user.is_active:
            login(request, user)
            log_audit(
                actor=user,
                module="accounts",
                action="USER_SIGNED_IN",
                target_type="User",
                target_id=user.id,
            )
            return redirect("dashboards:home")
        messages.error(request, "Invalid credentials or account not yet verified.")

    return render(request, "accounts/login.html")


def register_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("dashboards:home")

    if request.method == "POST":
        form = StudentRegistrationForm(request.POST)
        if form.is_valid():
            pending = form.build_pending_payload()
            try:
                raw_code = send_registration_otp_email(
                    full_name=pending["full_name"],
                    student_id=pending["student_id"],
                    email=pending["email"],
                )
            except Exception:
                logger.exception("Failed to send registration OTP email to %s", pending["email"])
                messages.error(
                    request,
                    "Could not send OTP email right now. Please check email settings and try again.",
                )
                return render(request, "accounts/register.html", {"form": form})

            now = timezone.now()
            expiry_minutes = getattr(settings, "OTP_EXPIRY_MINUTES", 10)
            request.session[PENDING_REG_SESSION_KEY] = {
                **pending,
                "otp_hash": make_password(raw_code),
                "otp_attempts": 0,
                "otp_created_at": now.isoformat(),
                "otp_expires_at": (now + timedelta(minutes=expiry_minutes)).isoformat(),
            }
            messages.success(
                request,
                f"We sent a 6-digit OTP to {pending['email']}. Verify it below to create your account.",
            )
            return redirect("accounts:verify_otp")
    else:
        form = StudentRegistrationForm()

    return render(request, "accounts/register.html", {"form": form})


def verify_otp_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("dashboards:home")

    pending = request.session.get(PENDING_REG_SESSION_KEY)
    if not isinstance(pending, dict):
        messages.info(request, "Fill in your registration details first to receive an OTP.")
        return redirect("accounts:register")

    max_attempts = getattr(settings, "OTP_MAX_ATTEMPTS", 5)

    if request.method == "POST":
        form = OTPVerificationForm(request.POST)
        if form.is_valid():
            code = form.cleaned_data["otp_code"]
            expires_at = datetime.fromisoformat(pending["otp_expires_at"])
            attempts = int(pending.get("otp_attempts", 0))

            if timezone.now() >= expires_at:
                messages.error(request, "This OTP has expired. Please click Resend OTP for a fresh code.")
            elif attempts >= max_attempts:
                messages.error(request, "Too many wrong OTP attempts. Please click Resend OTP for a new code.")
            elif not check_password(code, pending["otp_hash"]):
                attempts += 1
                pending["otp_attempts"] = attempts
                request.session[PENDING_REG_SESSION_KEY] = pending
                request.session.modified = True
                remaining = max(0, max_attempts - attempts)
                if remaining == 0:
                    messages.error(request, "Incorrect OTP. Maximum attempts reached — please click Resend OTP.")
                else:
                    messages.error(request, f"Incorrect OTP. {remaining} attempt(s) remaining.")
            else:
                if User.objects.filter(
                    Q(username__iexact=pending["student_id"])
                    | Q(institutional_id__iexact=pending["student_id"])
                    | Q(email__iexact=pending["email"])
                ).exists():
                    request.session.pop(PENDING_REG_SESSION_KEY, None)
                    messages.error(
                        request,
                        "This Student ID or DIU email was already registered. Please sign in or register again.",
                    )
                    return redirect("accounts:register")

                user = User.objects.create(
                    username=pending["student_id"],
                    institutional_id=pending["student_id"],
                    first_name=pending["full_name"],
                    email=pending["email"],
                    password=pending["password_hash"],
                    role=OperationalRole.STUDENT,
                    is_active=True,
                    email_verified=True,
                )
                log_audit(
                    actor=user,
                    module="accounts",
                    action="STUDENT_REGISTERED",
                    target_type="User",
                    target_id=user.id,
                    metadata={
                        "institutional_id": user.institutional_id,
                        "email": user.email,
                        "email_verified": True,
                    },
                )
                request.session.pop(PENDING_REG_SESSION_KEY, None)
                messages.success(
                    request,
                    f"Email verified & account created for {user.institutional_id}! You can now sign in with your ID and password.",
                )
                return redirect("accounts:login")
    else:
        form = OTPVerificationForm()

    return render(
        request,
        "accounts/verify_otp.html",
        {
            "form": form,
            "pending_user": {
                "institutional_id": pending["student_id"],
                "email": pending["email"],
                "full_name": pending["full_name"],
            },
            "expiry_minutes": getattr(settings, "OTP_EXPIRY_MINUTES", 10),
        },
    )


@require_POST
def resend_otp_view(request: HttpRequest) -> HttpResponse:
    purpose = request.POST.get("purpose", EmailVerificationOTP.Purpose.REGISTRATION)

    if purpose == EmailVerificationOTP.Purpose.PASSWORD_RESET:
        user_id = request.session.get(RESET_PASSWORD_SESSION_KEY)
        if not user_id:
            messages.error(request, "Session expired. Please start again.")
            return redirect("accounts:forgot_password")

        user = User.objects.filter(id=user_id, is_active=True).first()
        if user is None:
            return redirect("accounts:forgot_password")

        try:
            issue_otp(user, EmailVerificationOTP.Purpose.PASSWORD_RESET, enforce_cooldown=True)
            messages.success(request, f"A fresh 6-digit OTP was sent to {user.email}.")
        except OTPCooldownError as exc:
            messages.warning(request, str(exc))
        except Exception:
            logger.exception("Failed to resend password reset OTP email to %s", user.email)
            messages.error(request, "Could not send OTP email. Please check email server settings.")
        return redirect("accounts:reset_password")

    pending = request.session.get(PENDING_REG_SESSION_KEY)
    if not isinstance(pending, dict):
        messages.error(request, "Registration session expired. Please register again.")
        return redirect("accounts:register")

    now = timezone.now()
    cooldown_seconds = getattr(settings, "OTP_RESEND_COOLDOWN_SECONDS", 60)
    created_at = datetime.fromisoformat(pending["otp_created_at"])
    elapsed = (now - created_at).total_seconds()
    if elapsed < cooldown_seconds:
        remaining = max(1, int(cooldown_seconds - elapsed))
        messages.warning(request, f"Please wait {remaining} seconds before requesting another OTP.")
        return redirect("accounts:verify_otp")

    try:
        raw_code = send_registration_otp_email(
            full_name=pending["full_name"],
            student_id=pending["student_id"],
            email=pending["email"],
        )
    except Exception:
        logger.exception("Failed to resend registration OTP email to %s", pending["email"])
        messages.error(request, "Could not send OTP email. Please check email server settings.")
        return redirect("accounts:verify_otp")

    expiry_minutes = getattr(settings, "OTP_EXPIRY_MINUTES", 10)
    pending["otp_hash"] = make_password(raw_code)
    pending["otp_attempts"] = 0
    pending["otp_created_at"] = now.isoformat()
    pending["otp_expires_at"] = (now + timedelta(minutes=expiry_minutes)).isoformat()
    request.session[PENDING_REG_SESSION_KEY] = pending
    request.session.modified = True
    messages.success(request, f"A fresh 6-digit OTP was sent to {pending['email']}.")
    return redirect("accounts:verify_otp")


def forgot_password_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("dashboards:home")

    if request.method == "POST":
        form = ForgotPasswordRequestForm(request.POST)
        if form.is_valid():
            identifier = form.cleaned_data["identifier"]
            user = User.objects.filter(
                Q(institutional_id__iexact=identifier)
                | Q(email__iexact=identifier)
                | Q(username__iexact=identifier)
            ).first()

            if user is None or not user.email:
                messages.error(request, "No CampusHub account found with that ID or email.")
            elif not user.is_active:
                messages.error(request, "This account is disabled. Contact System Administrator.")
            else:
                request.session[RESET_PASSWORD_SESSION_KEY] = str(user.id)
                try:
                    issue_otp(
                        user,
                        EmailVerificationOTP.Purpose.PASSWORD_RESET,
                        enforce_cooldown=False,
                    )
                    messages.success(
                        request,
                        f"We sent a 6-digit password reset OTP to {user.email}.",
                    )
                except Exception:
                    logger.exception("Failed to send password reset OTP email to %s", user.email)
                    messages.error(
                        request,
                        "Could not send reset OTP right now. Check email settings and click Resend OTP.",
                    )
                return redirect("accounts:reset_password")
    else:
        form = ForgotPasswordRequestForm()

    return render(request, "accounts/forgot_password.html", {"form": form})


def reset_password_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        return redirect("dashboards:home")

    user_id = request.session.get(RESET_PASSWORD_SESSION_KEY)
    if not user_id:
        messages.info(request, "Enter your Student ID or DIU email to request a reset OTP.")
        return redirect("accounts:forgot_password")

    user = User.objects.filter(id=user_id, is_active=True).first()
    if user is None:
        request.session.pop(RESET_PASSWORD_SESSION_KEY, None)
        return redirect("accounts:forgot_password")

    if request.method == "POST":
        form = ForgotPasswordResetForm(request.POST, user=user)
        if form.is_valid():
            otp, error_msg = _validate_otp_attempt(
                user=user,
                purpose=EmailVerificationOTP.Purpose.PASSWORD_RESET,
                raw_code=form.cleaned_data["otp_code"],
            )
            if error_msg or otp is None:
                messages.error(request, error_msg or "Invalid OTP.")
            else:
                otp.used_at = timezone.now()
                otp.save(update_fields=["used_at"])
                user.set_password(form.cleaned_data["new_password"])
                user.save(update_fields=["password"])
                log_audit(
                    actor=user,
                    module="accounts",
                    action="PASSWORD_RESET_COMPLETED",
                    target_type="User",
                    target_id=user.id,
                )
                request.session.pop(RESET_PASSWORD_SESSION_KEY, None)
                messages.success(
                    request,
                    "Password updated successfully! Sign in with your Student ID and new password.",
                )
                return redirect("accounts:login")
    else:
        form = ForgotPasswordResetForm(user=user)

    return render(
        request,
        "accounts/reset_password.html",
        {
            "form": form,
            "reset_user": user,
            "expiry_minutes": getattr(settings, "OTP_EXPIRY_MINUTES", 10),
        },
    )


@require_POST
def logout_view(request: HttpRequest) -> HttpResponse:
    if request.user.is_authenticated:
        log_audit(
            actor=request.user,
            module="accounts",
            action="USER_SIGNED_OUT",
            target_type="User",
            target_id=request.user.id,
        )
        logout(request)
    return redirect("accounts:login")


@role_required(OperationalRole.SYSTEM_ADMIN)
def admin_users_view(request: HttpRequest) -> HttpResponse:
    if request.method == "POST":
        target = get_object_or_404(User, id=request.POST.get("user_id"))
        new_role = request.POST.get("role", target.role)
        new_active = request.POST.get("is_active") == "on"

        valid_roles = {choice[0] for choice in OperationalRole.choices}
        if new_role not in valid_roles:
            messages.error(request, "Invalid operational role selected.")
            return redirect("accounts:admin_users")

        # ADM-01 Alt Flow 1.d: prevent disabling or demoting the last active System Administrator
        is_leaving_admin = target.role == OperationalRole.SYSTEM_ADMIN and (
            not new_active or new_role != OperationalRole.SYSTEM_ADMIN
        )
        active_admins = User.objects.filter(role=OperationalRole.SYSTEM_ADMIN, is_active=True).count()
        if is_leaving_admin and active_admins <= 1:
            messages.error(request, "Blocked: cannot disable or demote the last active System Administrator.")
            return redirect("accounts:admin_users")

        old_state = {"role": target.role, "is_active": target.is_active}
        target.role = new_role
        target.is_active = new_active
        target.save(update_fields=["role", "is_active"])

        log_audit(
            actor=request.user,
            module="accounts",
            action="ACCOUNT_ROLE_UPDATED",
            target_type="User",
            target_id=target.id,
            reason=request.POST.get("reason", "Administrative update"),
            metadata={"before": old_state, "after": {"role": target.role, "is_active": target.is_active}},
        )
        messages.success(request, f"Updated {target.institutional_id} successfully.")
        return redirect("accounts:admin_users")

    context = {
        "users": User.objects.all().order_by("role", "institutional_id"),
        "roles": OperationalRole.choices,
        "audit_events": AuditEvent.objects.select_related("actor")[:30],
    }
    return render(request, "accounts/admin_users.html", context)
