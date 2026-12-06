from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.forms import (
    AdminCreateUserForm,
    ForgotPasswordRequestForm,
    ForgotPasswordResetForm,
    LibraryPolicyConfigForm,
    OTPVerificationForm,
    StudentRegistrationForm,
    SystemPolicyForm,
)
from apps.accounts.models import (
    AuditEvent,
    EmailVerificationOTP,
    Notification,
    OperationalRole,
    SystemPolicy,
    TechnicalIncident,
    User,
    log_audit,
    notify_user,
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

    login_portal = (request.POST.get("login_portal") or request.GET.get("portal") or "student").strip().lower()
    if login_portal not in {"student", "employee"}:
        login_portal = "student"

    if request.method == "POST":
        identifier = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        submitted_portal = (request.POST.get("login_portal") or "").strip().lower()

        matched_user = User.objects.filter(
            Q(institutional_id__iexact=identifier) | Q(username__iexact=identifier)
        ).first()
        login_username = matched_user.username if matched_user else identifier

        user = authenticate(request, username=login_username, password=password)
        if user is not None and user.is_active:
            if (submitted_portal == "student" and user.role != OperationalRole.STUDENT) or (
                submitted_portal == "employee" and user.role == OperationalRole.STUDENT
            ):
                messages.error(
                    request,
                    "Invalid credentials or portal mismatch. Please check your selected login tab and try again.",
                )
                return render(request, "accounts/login.html", {"login_portal": login_portal})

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

    return render(request, "accounts/login.html", {"login_portal": login_portal})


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
    create_form = AdminCreateUserForm()

    if request.method == "POST":
        if request.POST.get("form_type") == "create_user":
            return admin_create_user_view(request)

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
        target.is_staff = new_role == OperationalRole.SYSTEM_ADMIN
        target.save(update_fields=["role", "is_active", "is_staff"])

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

    audit_qs = AuditEvent.objects.select_related("actor")
    module_filter = request.GET.get("module", "").strip()
    action_filter = request.GET.get("action", "").strip()
    if module_filter:
        audit_qs = audit_qs.filter(module__iexact=module_filter)
    if action_filter:
        audit_qs = audit_qs.filter(action__icontains=action_filter)

    context = {
        "users": User.objects.all().order_by("role", "institutional_id"),
        "roles": OperationalRole.choices,
        "create_form": create_form,
        "audit_events": audit_qs[:50],
        "module_filter": module_filter,
        "action_filter": action_filter,
        "audit_modules": sorted(set(AuditEvent.objects.values_list("module", flat=True))),
    }
    return render(request, "accounts/admin_users.html", context)


@require_POST
@role_required(OperationalRole.SYSTEM_ADMIN)
def admin_create_user_view(request: HttpRequest) -> HttpResponse:
    form = AdminCreateUserForm(request.POST)
    if form.is_valid():
        cd = form.cleaned_data
        new_user = User.objects.create_user(
            username=cd["username"],
            institutional_id=cd["institutional_id"],
            first_name=cd["full_name"],
            email=cd["email"],
            password=cd["password"],
            role=cd["role"],
            is_active=True,
            email_verified=True,
            is_staff=cd["role"] == OperationalRole.SYSTEM_ADMIN,
        )
        log_audit(
            actor=request.user,
            module="accounts",
            action="ACCOUNT_CREATED",
            target_type="User",
            target_id=new_user.id,
            reason=request.POST.get("reason", "System Administrator account provisioning"),
            metadata={
                "institutional_id": new_user.institutional_id,
                "username": new_user.username,
                "role": new_user.role,
            },
        )
        notify_user(
            recipient=new_user,
            module="accounts",
            title="Welcome to CampusHub",
            message=f"Your {new_user.get_role_display()} account ({new_user.institutional_id}) has been provisioned.",
            link_url="/",
        )
        messages.success(
            request,
            f"Provisioned {new_user.get_role_display()} account {new_user.institutional_id}.",
        )
        return redirect("accounts:admin_users")

    context = {
        "users": User.objects.all().order_by("role", "institutional_id"),
        "roles": OperationalRole.choices,
        "create_form": form,
        "audit_events": AuditEvent.objects.select_related("actor")[:50],
        "module_filter": "",
        "action_filter": "",
        "audit_modules": sorted(set(AuditEvent.objects.values_list("module", flat=True))),
    }
    for field, errs in form.errors.items():
        for err in errs:
            messages.error(request, f"{field}: {err}")
    return render(request, "accounts/admin_users.html", context)


@role_required(OperationalRole.SYSTEM_ADMIN, OperationalRole.LIBRARY_SUPERVISOR)
def policy_config_view(request: HttpRequest) -> HttpResponse:
    from apps.library.models import BookingPolicy

    booking_policy = BookingPolicy.get_active()
    system_policy = SystemPolicy.get_active()
    is_sysadmin = request.user.role == OperationalRole.SYSTEM_ADMIN

    lib_form = LibraryPolicyConfigForm(
        initial={
            "max_consecutive_sessions": booking_policy.max_consecutive_sessions,
            "allow_multiple_bookings_per_day": booking_policy.allow_multiple_bookings_per_day,
            "checkin_grace_minutes": booking_policy.checkin_grace_minutes,
            "invite_expiry_minutes": booking_policy.invite_expiry_minutes,
            "max_daily_cancellations": booking_policy.max_daily_cancellations,
        }
    )
    sys_form = SystemPolicyForm(
        initial={
            "max_attachment_mb": system_policy.max_attachment_mb,
            "audit_retention_days": system_policy.audit_retention_days,
            "notification_retention_days": system_policy.notification_retention_days,
            "forecast_horizon_days": system_policy.forecast_horizon_days,
            "system_notice": system_policy.system_notice,
        }
    )

    if request.method == "POST":
        scope = request.POST.get("scope", "library")
        reason = request.POST.get("reason", "").strip() or "Policy update"

        if scope == "system":
            if not is_sysadmin:
                raise PermissionDenied(
                    "Delegated scope restriction (ADM-02 Alt 1.a): Library Supervisors may only modify library booking policies."
                )
            sys_form = SystemPolicyForm(request.POST)
            if sys_form.is_valid():
                cd = sys_form.cleaned_data
                before = {
                    "max_attachment_mb": system_policy.max_attachment_mb,
                    "audit_retention_days": system_policy.audit_retention_days,
                    "notification_retention_days": system_policy.notification_retention_days,
                    "forecast_horizon_days": system_policy.forecast_horizon_days,
                    "system_notice": system_policy.system_notice,
                }
                system_policy.max_attachment_mb = cd["max_attachment_mb"]
                system_policy.audit_retention_days = cd["audit_retention_days"]
                system_policy.notification_retention_days = cd["notification_retention_days"]
                system_policy.forecast_horizon_days = cd["forecast_horizon_days"]
                system_policy.system_notice = cd["system_notice"].strip()
                system_policy.updated_by = request.user
                system_policy.save()
                log_audit(
                    actor=request.user,
                    module="accounts",
                    action="SYSTEM_POLICY_UPDATED",
                    target_type="SystemPolicy",
                    target_id=system_policy.id,
                    reason=reason,
                    metadata={"before": before, "after": cd},
                )
                messages.success(request, "System & retention policies updated and audited.")
                return redirect("accounts:policy_config")
            messages.error(request, "Invalid system policy parameters. Check numeric ranges.")
        else:
            lib_form = LibraryPolicyConfigForm(request.POST)
            if lib_form.is_valid():
                cd = lib_form.cleaned_data
                before = {
                    "max_consecutive_sessions": booking_policy.max_consecutive_sessions,
                    "allow_multiple_bookings_per_day": booking_policy.allow_multiple_bookings_per_day,
                    "checkin_grace_minutes": booking_policy.checkin_grace_minutes,
                    "invite_expiry_minutes": booking_policy.invite_expiry_minutes,
                    "max_daily_cancellations": booking_policy.max_daily_cancellations,
                }
                booking_policy.max_consecutive_sessions = cd["max_consecutive_sessions"]
                booking_policy.allow_multiple_bookings_per_day = cd["allow_multiple_bookings_per_day"]
                booking_policy.checkin_grace_minutes = cd["checkin_grace_minutes"]
                booking_policy.invite_expiry_minutes = cd["invite_expiry_minutes"]
                booking_policy.max_daily_cancellations = cd["max_daily_cancellations"]
                booking_policy.updated_by = request.user
                booking_policy.save()
                log_audit(
                    actor=request.user,
                    module="library",
                    action="BOOKING_POLICY_UPDATED",
                    target_type="BookingPolicy",
                    target_id=booking_policy.id,
                    reason=reason,
                    metadata={"before": before, "after": cd},
                )
                messages.success(request, "Library booking policy updated and audited.")
                return redirect("accounts:policy_config")
            messages.error(request, "Invalid library booking policy parameters. Check numeric ranges.")

    context = {
        "booking_policy": booking_policy,
        "system_policy": system_policy,
        "lib_form": lib_form,
        "sys_form": sys_form,
        "is_sysadmin": is_sysadmin,
    }
    return render(request, "accounts/policies.html", context)


@role_required(OperationalRole.IT_STAFF, OperationalRole.SYSTEM_ADMIN)
def ops_health_view(request: HttpRequest) -> HttpResponse:
    from apps.facilities.models import FacilityTicket
    from apps.forecasting.models import ForecastRun
    from apps.library.models import AttendeeSessionAllocation, BookingPolicy, LibrarySeat, Reservation
    from apps.lost_found.models import LostFoundReport

    t0 = time.perf_counter()
    db_ok = True
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
    except Exception:
        db_ok = False
    db_latency_ms = round((time.perf_counter() - t0) * 1000, 2)

    latest_forecast = ForecastRun.objects.first()
    table_counts = {
        "Users": User.objects.count(),
        "Library Seats": LibrarySeat.objects.count(),
        "Reservations": Reservation.objects.count(),
        "Session Allocations": AttendeeSessionAllocation.objects.count(),
        "Lost & Found Reports": LostFoundReport.objects.count(),
        "Facility Tickets": FacilityTicket.objects.count(),
        "Audit Events": AuditEvent.objects.count(),
        "Technical Incidents": TechnicalIncident.objects.count(),
    }

    integrity_checks = [
        {
            "check": "Database Engine Reachable",
            "passed": db_ok,
            "detail": f"{connection.vendor} ({db_latency_ms} ms)",
        },
        {
            "check": "Active Library Booking Policy Present",
            "passed": BookingPolicy.objects.filter(is_active=True).exists(),
            "detail": "BookingPolicy.get_active() ready",
        },
        {
            "check": "Active System Policy Present",
            "passed": SystemPolicy.objects.filter(is_active=True).exists(),
            "detail": "SystemPolicy.get_active() ready",
        },
        {
            "check": "Active System Administrator Guard",
            "passed": User.objects.filter(role=OperationalRole.SYSTEM_ADMIN, is_active=True).exists(),
            "detail": f"{User.objects.filter(role=OperationalRole.SYSTEM_ADMIN, is_active=True).count()} active admin(s)",
        },
    ]

    module_filter = request.GET.get("module", "").strip()
    ops_audit = AuditEvent.objects.select_related("actor")
    if module_filter:
        ops_audit = ops_audit.filter(module__iexact=module_filter)

    context = {
        "db_ok": db_ok,
        "db_latency_ms": db_latency_ms,
        "db_vendor": connection.vendor,
        "latest_forecast": latest_forecast,
        "table_counts": table_counts,
        "integrity_checks": integrity_checks,
        "incidents": TechnicalIncident.objects.select_related("reported_by").all()[:25],
        "severities": TechnicalIncident.Severity.choices,
        "incident_statuses": TechnicalIncident.Status.choices,
        "ops_audit": ops_audit[:30],
        "module_filter": module_filter,
        "audit_modules": sorted(set(AuditEvent.objects.values_list("module", flat=True))),
    }
    return render(request, "accounts/ops_health.html", context)


@require_POST
@role_required(OperationalRole.IT_STAFF, OperationalRole.SYSTEM_ADMIN)
def ops_incident_create_view(request: HttpRequest) -> HttpResponse:
    title = request.POST.get("title", "").strip()
    if not title:
        messages.error(request, "Incident title is required.")
        return redirect("accounts:ops_health")

    severity = request.POST.get("severity", TechnicalIncident.Severity.MEDIUM)
    if severity not in {c[0] for c in TechnicalIncident.Severity.choices}:
        severity = TechnicalIncident.Severity.MEDIUM

    is_security = request.POST.get("is_security_related") == "on"
    initial_status = (
        TechnicalIncident.Status.ESCALATED_SECURITY
        if is_security
        else TechnicalIncident.Status.OPEN
    )

    incident = TechnicalIncident.objects.create(
        title=title,
        affected_module=request.POST.get("affected_module", "system").strip() or "system",
        severity=severity,
        status=initial_status,
        diagnosis_notes=request.POST.get("diagnosis_notes", "").strip(),
        is_security_related=is_security,
        reported_by=request.user,
    )
    log_audit(
        actor=request.user,
        module="accounts",
        action="INCIDENT_ESCALATED_SECURITY" if is_security else "INCIDENT_OPENED",
        target_type="TechnicalIncident",
        target_id=incident.id,
        reason=incident.title,
        metadata={"severity": incident.severity, "status": incident.status},
    )
    if is_security:
        recipients = User.objects.filter(
            role__in=[OperationalRole.SYSTEM_ADMIN, OperationalRole.SECURITY_OFFICER],
            is_active=True,
        )
        for rec in recipients:
            notify_user(
                recipient=rec,
                module="ops",
                title="Security-Flagged Technical Incident",
                message=f"[{incident.severity}] {incident.title} ({incident.affected_module})",
                link_url="/accounts/ops/health/" if rec.role == OperationalRole.SYSTEM_ADMIN else "/",
            )
    messages.success(request, f"Technical incident logged ({incident.get_status_display()}).")
    return redirect("accounts:ops_health")


@require_POST
@role_required(OperationalRole.IT_STAFF, OperationalRole.SYSTEM_ADMIN)
def ops_incident_update_view(request: HttpRequest, incident_id: uuid.UUID) -> HttpResponse:
    incident = get_object_or_404(TechnicalIncident, id=incident_id)
    new_status = request.POST.get("status", incident.status)
    if new_status not in {c[0] for c in TechnicalIncident.Status.choices}:
        messages.error(request, "Invalid incident status.")
        return redirect("accounts:ops_health")

    diagnosis = request.POST.get("diagnosis_notes", "").strip()
    mitigation = request.POST.get("mitigation_notes", "").strip()
    if new_status == TechnicalIncident.Status.RESOLVED and not (mitigation or incident.mitigation_notes):
        messages.error(request, "Resolving an incident requires mitigation notes.")
        return redirect("accounts:ops_health")

    old_status = incident.status
    incident.status = new_status
    if diagnosis:
        incident.diagnosis_notes = diagnosis
    if mitigation:
        incident.mitigation_notes = mitigation
    if new_status == TechnicalIncident.Status.ESCALATED_SECURITY:
        incident.is_security_related = True
    if new_status == TechnicalIncident.Status.RESOLVED:
        incident.resolved_at = timezone.now()
    incident.save()

    action = (
        "INCIDENT_ESCALATED_SECURITY"
        if new_status == TechnicalIncident.Status.ESCALATED_SECURITY
        else "INCIDENT_UPDATED"
    )
    log_audit(
        actor=request.user,
        module="accounts",
        action=action,
        target_type="TechnicalIncident",
        target_id=incident.id,
        reason=mitigation or diagnosis or f"{old_status} -> {new_status}",
        metadata={"from": old_status, "to": new_status},
    )
    if new_status == TechnicalIncident.Status.ESCALATED_SECURITY and old_status != new_status:
        for rec in User.objects.filter(
            role__in=[OperationalRole.SYSTEM_ADMIN, OperationalRole.SECURITY_OFFICER],
            is_active=True,
        ):
            notify_user(
                recipient=rec,
                module="ops",
                title="Incident Escalated to Security",
                message=f"Incident '{incident.title}' was escalated by {request.user.institutional_id}.",
                link_url="/accounts/ops/health/" if rec.role == OperationalRole.SYSTEM_ADMIN else "/",
            )

    messages.success(request, f"Incident updated to {incident.get_status_display()}.")
    return redirect("accounts:ops_health")


@role_required(OperationalRole.IT_STAFF, OperationalRole.SYSTEM_ADMIN)
def ops_backup_export_view(request: HttpRequest) -> HttpResponse:
    """Safe prototype JSON configuration & metadata backup snapshot (OPS-02, NFR-REL-02)."""
    from apps.facilities.models import FacilityTicket
    from apps.forecasting.models import ForecastRun
    from apps.library.models import BookingPolicy, LibrarySeat, LibraryZone, Reservation
    from apps.lost_found.models import LostFoundReport

    bp = BookingPolicy.get_active()
    sp = SystemPolicy.get_active()
    latest_fc = ForecastRun.objects.first()

    payload = {
        "exported_at": timezone.now().isoformat(),
        "exported_by": request.user.institutional_id,
        "service": "CampusHub Academic Prototype",
        "booking_policy": {
            "max_consecutive_sessions": bp.max_consecutive_sessions,
            "allow_multiple_bookings_per_day": bp.allow_multiple_bookings_per_day,
            "checkin_grace_minutes": bp.checkin_grace_minutes,
            "invite_expiry_minutes": bp.invite_expiry_minutes,
            "max_daily_cancellations": bp.max_daily_cancellations,
        },
        "system_policy": {
            "max_attachment_mb": sp.max_attachment_mb,
            "audit_retention_days": sp.audit_retention_days,
            "notification_retention_days": sp.notification_retention_days,
            "forecast_horizon_days": sp.forecast_horizon_days,
            "system_notice": sp.system_notice,
        },
        "library_zones": list(
            LibraryZone.objects.values("id", "name", "floor_no", "is_closed", "closure_reason")
        ),
        "counts": {
            "active_users": User.objects.filter(is_active=True).count(),
            "library_seats": LibrarySeat.objects.count(),
            "reservations": Reservation.objects.count(),
            "lost_found_reports": LostFoundReport.objects.count(),
            "facility_tickets": FacilityTicket.objects.count(),
            "audit_events": AuditEvent.objects.count(),
            "open_incidents": TechnicalIncident.objects.exclude(
                status=TechnicalIncident.Status.RESOLVED
            ).count(),
        },
        "latest_forecast": (
            {
                "model_version": latest_fc.model_version,
                "model_mae": latest_fc.model_mae,
                "baseline_mae": latest_fc.baseline_mae,
                "is_synthetic_data": latest_fc.is_synthetic_data,
                "generated_at": latest_fc.generated_at.isoformat(),
            }
            if latest_fc
            else None
        ),
    }

    log_audit(
        actor=request.user,
        module="accounts",
        action="SYSTEM_BACKUP_EXPORTED",
        target_type="SystemBackupSnapshot",
        target_id=timezone.now().strftime("%Y%m%d%H%M%S"),
        reason="OPS-02 JSON configuration & operational snapshot export",
    )

    resp = HttpResponse(
        json.dumps(payload, indent=2),
        content_type="application/json",
    )
    resp["Content-Disposition"] = 'attachment; filename="campushub_ops_snapshot.json"'
    return resp


@login_required
def notifications_view(request: HttpRequest) -> HttpResponse:
    notifications = Notification.objects.filter(recipient=request.user)[:60]
    return render(request, "accounts/notifications.html", {"notifications": notifications})


@require_POST
@login_required
def mark_notification_read_view(request: HttpRequest, notif_id: uuid.UUID) -> HttpResponse:
    notif = get_object_or_404(Notification, id=notif_id)
    if notif.recipient_id != request.user.id:
        raise PermissionDenied("Cannot access or modify another user's notification.")
    if not notif.is_read:
        notif.is_read = True
        notif.save(update_fields=["is_read"])

    next_url = request.POST.get("next") or notif.link_url or "accounts:notifications"
    if next_url.startswith("/"):
        return redirect(next_url)
    return redirect("accounts:notifications")


@require_POST
@login_required
def mark_all_notifications_read_view(request: HttpRequest) -> HttpResponse:
    Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
    messages.success(request, "All notifications marked as read.")
    next_url = request.POST.get("next", "")
    if next_url.startswith("/"):
        return redirect(next_url)
    return redirect("accounts:notifications")
