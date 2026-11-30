from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from apps.accounts.models import AuditEvent, EmailVerificationOTP, User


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
