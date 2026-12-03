from __future__ import annotations

from datetime import time, timedelta
import pandas as pd
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import OperationalRole, User
from apps.forecasting.ml_pipeline import (
    _add_time_safe_lag_features,
    build_hybrid_training_dataset,
    run_demand_forecast,
)
from apps.forecasting.models import ForecastRun
from apps.library.models import (
    AttendeeSessionAllocation,
    LibrarySeat,
    LibrarySession,
    LibraryZone,
    Reservation,
)


class ForecastingSRSTestSuite(TestCase):
    """Covers SRS Section 35 ML Forecasting test cases TC-ML-001 through TC-ML-003."""

    def setUp(self) -> None:
        self.zone = LibraryZone.objects.create(name="Main Study Zone", floor_no=2)
        for idx in range(1, 6):
            LibrarySeat.objects.create(zone=self.zone, seat_code=f"M-{idx}")

        self.supervisor = User.objects.create_user(
            username="fc_sup",
            institutional_id="LIB-SUP-77",
            email="fcsup@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.LIBRARY_SUPERVISOR,
            email_verified=True,
        )
        self.student = User.objects.create_user(
            username="fc_stu",
            institutional_id="401-11-401",
            email="fcstu@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.STUDENT,
            email_verified=True,
        )

    def test_tc_ml_003_graceful_empty_state_and_role_boundaries(self):
        self.assertEqual(ForecastRun.objects.count(), 0)

        # Authorized staff & students see clean empty state when no forecast exists yet
        self.client.force_login(self.supervisor)
        empty_resp = self.client.get(reverse("forecasting:index"))
        self.assertEqual(empty_resp.status_code, 200)
        self.assertContains(empty_resp, "No forecast exists yet")

        # Student can view /forecasting/ (200) for study planning (LIB-10), but cannot trigger retraining (403)
        self.client.force_login(self.student)
        stu_resp = self.client.get(reverse("forecasting:index"))
        self.assertEqual(stu_resp.status_code, 200)
        self.assertNotContains(stu_resp, "Retrain &amp; Refresh Forecast")
        self.assertEqual(self.client.post(reverse("forecasting:generate")).status_code, 403)

        # Unrelated role (LF_REVIEWER) is denied /forecasting/ (403)
        lf_rev = User.objects.create_user(
            username="fc_lf",
            institutional_id="LF-REV-88",
            email="fclf@diu.edu.bd",
            password="Password#2026",
            role=OperationalRole.LF_REVIEWER,
            email_verified=True,
        )
        self.client.force_login(lf_rev)
        self.assertEqual(self.client.get(reverse("forecasting:index")).status_code, 403)

    def test_tc_ml_001_and_002_hybrid_anonymized_pipeline_metrics_and_zero_leakage(self):
        today = timezone.localdate()
        seat = self.zone.seats.first()

        # Seed 2 past operational days (< 14 threshold -> hybrid real+synthetic mode)
        for offset in (1, 2):
            d = today - timedelta(days=offset)
            sess = LibrarySession.objects.create(
                session_date=d,
                slot_order=2,
                label="Slot 2 (11:00-13:00)",
                start_time=time(11, 0),
                end_time=time(13, 0),
            )
            res = Reservation.objects.create(
                creator=self.student,
                operational_date=d,
                booking_type=Reservation.BookingType.INDIVIDUAL,
                status=Reservation.Status.COMPLETED,
            )
            AttendeeSessionAllocation.objects.create(
                reservation=res,
                attendee=self.student,
                seat=seat,
                session=sess,
                status=AttendeeSessionAllocation.AllocationStatus.CHECKED_IN,
            )

        df, real_days, is_synth = build_hybrid_training_dataset(
            zones=[self.zone], reference_today=today
        )
        self.assertEqual(real_days, 2)
        self.assertTrue(is_synth)
        # FR-ML-05: Zero personal student columns in ML training dataframe
        for forbidden_col in ("attendee_id", "institutional_id", "username", "email", "user_id"):
            self.assertNotIn(forbidden_col, df.columns)

        # Verify zero future data leakage in _add_time_safe_lag_features
        base_dates = [today - timedelta(days=20 - i) for i in range(10)]
        df_a = pd.DataFrame(
            [{"zone_id": 1, "date": d, "slot_order": 1, "demand": float(i + 1)} for i, d in enumerate(base_dates)]
        )
        df_b = df_a.copy()
        df_b.loc[df_b.index[-1], "demand"] = 9999.0  # Huge future spike on last day
        lag_a = _add_time_safe_lag_features(df_a)
        lag_b = _add_time_safe_lag_features(df_b)
        # Earlier rows MUST have identical lag features regardless of future spike
        self.assertListEqual(
            list(lag_a["lag_7d_demand"].iloc[:-1]),
            list(lag_b["lag_7d_demand"].iloc[:-1]),
        )

        # Run full forecast pipeline and verify metadata + caveat on /forecasting/ and /library/
        run = run_demand_forecast(actor=self.supervisor, horizon_days=3)
        self.assertEqual(run.real_days_used, 2)
        self.assertTrue(run.is_synthetic_data)
        self.assertGreaterEqual(run.model_mae, 0.0)
        self.assertGreaterEqual(run.model_rmse, 0.0)
        self.assertGreaterEqual(run.baseline_mae, 0.0)
        self.assertIn("ESTIMATE ONLY", run.caveat_notice)
        self.assertEqual(run.predictions.count(), 3 * 4)

        self.client.force_login(self.supervisor)
        fc_resp = self.client.get(reverse("forecasting:index"))
        self.assertEqual(fc_resp.status_code, 200)
        self.assertContains(fc_resp, run.model_version)
        self.assertContains(fc_resp, "ESTIMATE ONLY")

        # Student sees separated ML Estimate badge on /library/
        LibrarySession.objects.create(
            session_date=today,
            slot_order=1,
            label="Slot 1 (09:00-11:00)",
            start_time=time(9, 0),
            end_time=time(11, 0),
        )
        self.client.force_login(self.student)
        lib_resp = self.client.get(reverse("library:index"), {"date": today.isoformat()})
        self.assertEqual(lib_resp.status_code, 200)
        self.assertContains(lib_resp, "ML ESTIMATE")
