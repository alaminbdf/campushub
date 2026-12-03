from __future__ import annotations

import uuid
from typing import Any
from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import PermissionDenied
from django.db import models
from django.utils import timezone


class OperationalRole(models.TextChoices):
    """Exact 9 operational roles in the CampusHub SRS baseline (no Faculty role)."""

    STUDENT = "STUDENT", "Student"
    LIBRARY_STAFF = "LIBRARY_STAFF", "Library Staff"
    LIBRARY_SUPERVISOR = "LIBRARY_SUPERVISOR", "Library Supervisor"
    LF_REVIEWER = "LF_REVIEWER", "Lost and Found Reviewer"
    SECURITY_OFFICER = "SECURITY_OFFICER", "Security Officer"
    IT_STAFF = "IT_STAFF", "IT Staff"
    UTILITY_STAFF = "UTILITY_STAFF", "Utility Staff"
    MANAGEMENT_OFFICER = "MANAGEMENT_OFFICER", "Management Officer"
    SYSTEM_ADMIN = "SYSTEM_ADMIN", "System Administrator"


class User(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    institutional_id = models.CharField(max_length=32, unique=True)
    email = models.EmailField(unique=True)
    email_verified = models.BooleanField(default=False)
    role = models.CharField(
        max_length=32,
        choices=OperationalRole.choices,
        default=OperationalRole.STUDENT,
        db_index=True,
    )

    REQUIRED_FIELDS = ["email", "institutional_id"]

    def __str__(self) -> str:
        return f"{self.institutional_id} ({self.get_role_display()})"


class EmailVerificationOTP(models.Model):
    """Hashed 6-digit OTP for student registration & password reset email verification."""

    class Purpose(models.TextChoices):
        REGISTRATION = "REGISTRATION", "Registration"
        PASSWORD_RESET = "PASSWORD_RESET", "Password Reset"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="email_otps")
    purpose = models.CharField(
        max_length=20,
        choices=Purpose.choices,
        default=Purpose.REGISTRATION,
        db_index=True,
    )
    code_hash = models.CharField(max_length=128)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_locked(self) -> bool:
        return self.attempts >= getattr(settings, "OTP_MAX_ATTEMPTS", 5)

    def verify_code(self, raw_code: str) -> bool:
        return check_password(raw_code, self.code_hash)

    def __str__(self) -> str:
        return f"{self.user.institutional_id} ({self.purpose})"


class AuditEvent(models.Model):
    """Immutable append-only audit trail (FR-ADM-04, NFR-SEC-03)."""

    id = models.BigAutoField(primary_key=True)
    actor = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="audit_events"
    )
    module = models.CharField(max_length=40, db_index=True)
    action = models.CharField(max_length=64, db_index=True)
    target_type = models.CharField(max_length=64)
    target_id = models.CharField(max_length=64)
    reason = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self.pk is not None:
            raise PermissionDenied("AuditEvent records are immutable.")
        super().save(*args, **kwargs)

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        raise PermissionDenied("AuditEvent records cannot be deleted.")


def log_audit(
    *,
    actor: User | None,
    module: str,
    action: str,
    target_type: str,
    target_id: Any,
    reason: str = "",
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    return AuditEvent.objects.create(
        actor=actor,
        module=module,
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        reason=reason,
        metadata=metadata or {},
    )


class Notification(models.Model):
    """Recipient-scoped cross-module in-app notification (FR-SH-01)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recipient = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="notifications"
    )
    module = models.CharField(max_length=40, db_index=True)
    title = models.CharField(max_length=140)
    message = models.TextField()
    link_url = models.CharField(max_length=255, blank=True)
    is_read = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"[{self.module}] -> {self.recipient.institutional_id}: {self.title}"


def notify_user(
    *,
    recipient: User | None,
    module: str,
    title: str,
    message: str,
    link_url: str = "",
) -> Notification | None:
    if recipient is None or not recipient.is_active:
        return None
    return Notification.objects.create(
        recipient=recipient,
        module=module,
        title=title,
        message=message,
        link_url=link_url,
    )


class SystemPolicy(models.Model):
    """Live configurable system & retention policy settings (FR-ADM-03, ADM-02)."""

    max_attachment_mb = models.PositiveSmallIntegerField(default=5)
    audit_retention_days = models.PositiveIntegerField(default=365)
    notification_retention_days = models.PositiveIntegerField(default=90)
    forecast_horizon_days = models.PositiveSmallIntegerField(default=3)
    system_notice = models.CharField(max_length=255, blank=True)
    is_active = models.BooleanField(default=True)
    updated_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_system_policies",
    )
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def get_active(cls) -> "SystemPolicy":
        policy = cls.objects.filter(is_active=True).order_by("-updated_at").first()
        return policy or cls.objects.create()


class TechnicalIncident(models.Model):
    """Operational technical incident & security escalation record (OPS-01)."""

    class Severity(models.TextChoices):
        LOW = "LOW", "Low"
        MEDIUM = "MEDIUM", "Medium"
        HIGH = "HIGH", "High"
        CRITICAL = "CRITICAL", "Critical"

    class Status(models.TextChoices):
        OPEN = "OPEN", "Open"
        DIAGNOSING = "DIAGNOSING", "Diagnosing"
        MITIGATED = "MITIGATED", "Mitigated"
        RESOLVED = "RESOLVED", "Resolved"
        ESCALATED_SECURITY = "ESCALATED_SECURITY", "Escalated (Security)"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    title = models.CharField(max_length=160)
    affected_module = models.CharField(max_length=40, default="system")
    severity = models.CharField(
        max_length=16, choices=Severity.choices, default=Severity.MEDIUM
    )
    status = models.CharField(
        max_length=24, choices=Status.choices, default=Status.OPEN
    )
    diagnosis_notes = models.TextField(blank=True)
    mitigation_notes = models.TextField(blank=True)
    is_security_related = models.BooleanField(default=False)
    reported_by = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="reported_incidents"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:
        return f"[{self.severity}/{self.status}] {self.title}"