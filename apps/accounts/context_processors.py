from __future__ import annotations

from typing import Any
from django.http import HttpRequest

from apps.accounts.models import Notification, SystemPolicy


def campus_shell_context(request: HttpRequest) -> dict[str, Any]:
    """Provides recipient-scoped notification counts and active system policy to base.html."""
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {
            "unread_notification_count": 0,
            "recent_notifications": [],
            "active_system_policy": None,
        }

    try:
        unread_count = Notification.objects.filter(recipient=user, is_read=False).count()
        recent = list(Notification.objects.filter(recipient=user)[:8])
    except Exception:
        unread_count = 0
        recent = []

    try:
        sys_policy = SystemPolicy.get_active()
    except Exception:
        sys_policy = None

    return {
        "unread_notification_count": unread_count,
        "recent_notifications": recent,
        "active_system_policy": sys_policy,
    }
