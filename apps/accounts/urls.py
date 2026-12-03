from django.urls import path
from apps.accounts import views

app_name = "accounts"

urlpatterns = [
    path("login/", views.login_view, name="login"),
    path("register/", views.register_view, name="register"),
    path("verify-otp/", views.verify_otp_view, name="verify_otp"),
    path("resend-otp/", views.resend_otp_view, name="resend_otp"),
    path("forgot-password/", views.forgot_password_view, name="forgot_password"),
    path("reset-password/", views.reset_password_view, name="reset_password"),
    path("logout/", views.logout_view, name="logout"),
    path("admin/users/", views.admin_users_view, name="admin_users"),
    path("admin/users/create/", views.admin_create_user_view, name="admin_create_user"),
    path("admin/policies/", views.policy_config_view, name="policy_config"),
    path("ops/health/", views.ops_health_view, name="ops_health"),
    path("ops/incidents/create/", views.ops_incident_create_view, name="ops_incident_create"),
    path("ops/incidents/<uuid:incident_id>/update/", views.ops_incident_update_view, name="ops_incident_update"),
    path("ops/backup/", views.ops_backup_export_view, name="ops_backup_export"),
    path("notifications/", views.notifications_view, name="notifications"),
    path("notifications/<uuid:notif_id>/read/", views.mark_notification_read_view, name="mark_notification_read"),
    path("notifications/read-all/", views.mark_all_notifications_read_view, name="mark_all_notifications_read"),
]
