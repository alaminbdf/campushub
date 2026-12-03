from __future__ import annotations

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import AuditEvent, Notification, OperationalRole, User, notify_user
from apps.library.models import LibrarySeat, LibraryZone


class DashboardsNotificationsAndSeederTests(TestCase):
    """Verifies all 9 role dashboards, notification isolation, audited CSV exports, /health/, and seeder idempotency."""

    def test_seed_demo_data_idempotent_and_all_9_role_dashboards_render(self):
        call_command("seed_demo_data")
        user_count_first = User.objects.count()
        zone_count_first = LibraryZone.objects.count()
        seat_count_first = LibrarySeat.objects.count()

        # Run a second time to verify strict idempotency
        call_command("seed_demo_data")
        self.assertEqual(User.objects.count(), user_count_first)
        self.assertEqual(LibraryZone.objects.count(), zone_count_first)
        self.assertEqual(LibrarySeat.objects.count(), seat_count_first)

        # Health endpoint check
        health = self.client.get(reverse("dashboards:health"))
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()["status"], "ok")

        # Every one of the 9 operational roles renders home dashboard (200 OK) without leaking secret L&F details
        for role_code, _ in OperationalRole.choices:
            u = User.objects.filter(role=role_code, is_active=True).first()
            self.assertIsNotNone(u, f"Missing seeded demo account for role {role_code}")
            self.client.force_login(u)
            resp = self.client.get(reverse("dashboards:home"))
            self.assertEqual(resp.status_code, 200, f"Dashboard failed for role {role_code}")
            self.assertNotContains(resp, "Casio fx-991EX with scratched initials")

    def test_notification_privacy_and_mark_read(self):
        u1 = User.objects.create_user(
            username="n_u1",
            institutional_id="501-11-501",
            email="nu1@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        u2 = User.objects.create_user(
            username="n_u2",
            institutional_id="502-11-502",
            email="nu2@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )
        notif = notify_user(
            recipient=u1,
            module="library",
            title="Private Invite Alert",
            message="Confidential notification for u1",
            link_url="/library/",
        )

        # u2 cannot see or mark u1's notification read (403)
        self.client.force_login(u2)
        list_u2 = self.client.get(reverse("accounts:notifications"))
        self.assertNotContains(list_u2, "Private Invite Alert")
        forbidden = self.client.post(reverse("accounts:mark_notification_read", args=[notif.id]))
        self.assertEqual(forbidden.status_code, 403)

        # u1 can view and mark own notification read
        self.client.force_login(u1)
        ok = self.client.post(reverse("accounts:mark_notification_read", args=[notif.id]))
        self.assertEqual(ok.status_code, 302)
        notif.refresh_from_db()
        self.assertTrue(notif.is_read)
        self.assertEqual(Notification.objects.filter(recipient=u1, is_read=False).count(), 0)

    def test_controlled_csv_exports_enforced_and_audited(self):
        call_command("seed_demo_data")
        mgr = User.objects.get(username="manager")
        sup = User.objects.get(username="libsuper")
        adm = User.objects.get(username="sysadmin")
        lf_rev = User.objects.get(username="lfreviewer")

        # Unauthorized role (LF_REVIEWER) blocked from CSV exports (403)
        self.client.force_login(lf_rev)
        self.assertEqual(
            self.client.get(reverse("dashboards:export_csv", args=["campus-kpis"])).status_code,
            403,
        )

        # Management Officer can export campus-kpis and library-utilization, blocked from raw audit-logs
        self.client.force_login(mgr)
        kpi_csv = self.client.get(reverse("dashboards:export_csv", args=["campus-kpis"]))
        self.assertEqual(kpi_csv.status_code, 200)
        self.assertEqual(kpi_csv["Content-Type"], "text/csv")
        self.assertEqual(
            self.client.get(reverse("dashboards:export_csv", args=["audit-logs"])).status_code,
            403,
        )

        # Library Supervisor can export library-utilization and library-scoped audit-logs
        self.client.force_login(sup)
        lib_csv = self.client.get(reverse("dashboards:export_csv", args=["library-utilization"]))
        self.assertEqual(lib_csv.status_code, 200)

        # System Admin can export full audit-logs
        self.client.force_login(adm)
        aud_csv = self.client.get(reverse("dashboards:export_csv", args=["audit-logs"]))
        self.assertEqual(aud_csv.status_code, 200)
        self.assertTrue(AuditEvent.objects.filter(action="CSV_REPORT_EXPORTED").exists())
