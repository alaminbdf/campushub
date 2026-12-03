from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from apps.accounts.models import (
    AuditEvent,
    EmailVerificationOTP,
    Notification,
    SystemPolicy,
    TechnicalIncident,
    User,
)


@admin.register(User)
class CustomUserAdmin(UserAdmin):
    list_display = ("username", "institutional_id", "email", "role", "email_verified", "is_active")
    list_filter = ("role", "email_verified", "is_active")
    fieldsets = UserAdmin.fieldsets + (
        ("CampusHub Identity", {"fields": ("institutional_id", "role", "email_verified")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "username",
                    "institutional_id",
                    "email",
                    "first_name",
                    "role",
                    "password1",
                    "password2",
                ),
            },
        ),
    )


@admin.register(EmailVerificationOTP)
class EmailVerificationOTPAdmin(admin.ModelAdmin):
    list_display = ("user", "purpose", "attempts", "expires_at", "used_at", "created_at")
    list_filter = ("purpose",)
    exclude = ("code_hash",)
    readonly_fields = ("user", "purpose", "attempts", "expires_at", "used_at", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ("created_at", "actor", "module", "action", "target_type", "target_id")
    list_filter = ("module", "action")
    readonly_fields = ("actor", "module", "action", "target_type", "target_id", "reason", "metadata", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("created_at", "recipient", "module", "title", "is_read")
    list_filter = ("module", "is_read")


@admin.register(SystemPolicy)
class SystemPolicyAdmin(admin.ModelAdmin):
    list_display = ("max_attachment_mb", "audit_retention_days", "forecast_horizon_days", "is_active", "updated_at")


@admin.register(TechnicalIncident)
class TechnicalIncidentAdmin(admin.ModelAdmin):
    list_display = ("created_at", "title", "affected_module", "severity", "status", "is_security_related")
    list_filter = ("severity", "status", "is_security_related")
