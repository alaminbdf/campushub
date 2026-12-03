# CampusHub Engineering Contribution Journal

This engineering journal records the module ownership, architectural decisions, and SRS traceability across the two capstone developers of **CampusHub — Centralized Campus Service Management System**.

**Project Team**
- **Developer A:** Abdullah Al Shahriar Shobuj (`@Shahriar-786`)
- **Developer B:** Md Alamin (`@alaminbdf`)

---

## Entry 01 — Modular Django 5.2 Scaffold, Configuration & Deployment Blueprint
- **Contributor:** Md Alamin (`@alaminbdf`)
- **Reviewed By:** Abdullah Al Shahriar Shobuj (`@Shahriar-786`)
- **Code & Files Owned:**
  - `campushub/settings.py`, `campushub/urls.py`, `campushub/wsgi.py`, `campushub/asgi.py`, `manage.py`
  - `render.yaml`, `build.sh`, `requirements.txt`, `pytest.ini`, `.env.example`
  - `templates/base.html` (glassmorphic sidebar navigation, academic prototype banner, notification bell drawer)
- **Engineering Notes:** Established the 6-app Django 5.2 LTS monolith (`accounts`, `library`, `lost_found`, `facilities`, `forecasting`, `dashboards`), SQLite/PostgreSQL `dj-database-url` switching, WhiteNoise static pipeline, and `/health/` readiness probe.

---

## Entry 02 — Custom UUID User, 9-Role RBAC, OTP Auth, Governance, Notifications & IT Ops
- **Contributor:** Md Alamin (`@alaminbdf`)
- **Reviewed By:** Abdullah Al Shahriar Shobuj (`@Shahriar-786`)
- **Code & Files Owned:**
  - `apps/accounts/models.py` (`User`, `OperationalRole` exact 9 roles, `EmailVerificationOTP`, immutable `AuditEvent` + `log_audit`, `Notification` + `notify_user`, `SystemPolicy`, `TechnicalIncident`)
  - `apps/accounts/permissions.py` (`@role_required` server-side deny-by-default decorator)
  - `apps/accounts/validators.py` (`validate_supporting_file` enforcing `.jpg/.jpeg/.png/.webp/.pdf` and configurable max MB)
  - `apps/accounts/context_processors.py`, `apps/accounts/otp.py`, `apps/accounts/forms.py`, `apps/accounts/views.py`, `apps/accounts/urls.py`
  - `templates/accounts/` (`login.html`, `register.html`, `verify_otp.html`, `forgot_password.html`, `reset_password.html`, `admin_users.html`, `policies.html`, `ops_health.html`, `notifications.html`)
- **Engineering Notes:** Preserved session-staged `@diu.edu.bd` (`XXX-XX-XXX`) registration OTP, cooldown, attempt lockout, and Brevo/SMTP support; added System Admin 9-role account provisioning (`ADM-01`), delegated Library vs. System policy configuration (`ADM-02`), IT Operations health/incident/JSON-snapshot console (`OPS-01`/`OPS-02`), and recipient-isolated notifications (`FR-SH-01`).

---

## Entry 03 — Library 3D Floorplan Studio, Multi-Attendee Group Consent & Concurrency Engine
- **Contributor:** Abdullah Al Shahriar Shobuj (`@Shahriar-786`)
- **Reviewed By:** Md Alamin (`@alaminbdf`)
- **Code & Files Owned:**
  - `apps/library/models.py` (`LibraryZone`, `LibrarySeat`, `LibrarySession`, `SeatClosure`, `BookingPolicy`, `Reservation`, `AttendeeSessionAllocation` with partial unique constraints across `PENDING`, `CONFIRMED`, `CHECKED_IN`)
  - `apps/library/services.py` (`create_reservation`, `expire_stale_group_invites`, `respond_to_group_invitation`, `modify_reservation`, `cancel_reservation`, `check_in_allocation`, `identify_expired_no_shows`, `release_expired_no_shows`, `set_allocation_hold_exception`, `close_seat_temporarily`, `reopen_seat_closure`, `set_zone_closure`)
  - `apps/library/views.py`, `apps/library/urls.py`, `templates/library/index.html`
- **Engineering Notes:** Implemented deterministic ascending lock acquisition (`User` -> `LibrarySession` -> `LibrarySeat`) inside `transaction.atomic()`, preventing last-seat overbooking, cross-creator daily limit bypasses, and reciprocal `A↔B` proxy bookings. Added multi-invitee group consent with configurable `invite_expires_at` auto-expiry, active-window check-in validation, pre-start modification renewing group consent, anti-manipulation cancel/rebook limits, two-stage no-show identification/release with hold exceptions, conflict-checked seat/zone closures, and supervisor audited overrides (`RESERVATION_OVERRIDE`).

---

## Entry 04 — Hybrid Anonymized Real + Synthetic ML Library Demand Forecasting
- **Contributor:** Abdullah Al Shahriar Shobuj (`@Shahriar-786`)
- **Reviewed By:** Md Alamin (`@alaminbdf`)
- **Code & Files Owned:**
  - `apps/forecasting/models.py` (`ForecastRun` with `real_days_used` & `is_synthetic_data`, `ForecastPrediction`)
  - `apps/forecasting/ml_pipeline.py` (`build_synthetic_history`, `build_hybrid_training_dataset`, `run_demand_forecast` using `RandomForestRegressor` vs. naive weekday-slot historical mean baseline)
  - `apps/forecasting/views.py`, `apps/forecasting/urls.py`, `templates/forecasting/index.html`
- **Engineering Notes:** Aggregated historical `AttendeeSessionAllocation` demand strictly by `(zone_id, date, slot_order)` with zero student PII (`FR-ML-05`), automatically blending labeled synthetic history when real operational days are `< 14`, enforcing chronological 80/20 evaluation with strictly past lag features, and restricting `/forecasting/` to operational staff while surfacing clearly badged expected-crowd estimates on `/library/`.

---

## Entry 05 — Lost & Found Verification, Clarification Loop, Auto-Matching & Custody Handover
- **Contributor:** Md Alamin (`@alaminbdf`)
- **Reviewed By:** Abdullah Al Shahriar Shobuj (`@Shahriar-786`)
- **Code & Files Owned:**
  - `apps/lost_found/models.py` (`LostFoundReport`, `PotentialMatch`, `OwnershipClaim`, `ItemHandover`, `LostFoundTransition`)
  - `apps/lost_found/views.py` (`auto_suggest_potential_matches`, `resubmit_report_view`, `withdraw_report_view`, `resubmit_claim_view`, protected attachment/evidence streaming views), `apps/lost_found/urls.py`
  - `templates/lost_found/index.html`
- **Engineering Notes:** Closed student `NEEDS_INFO` and `NEEDS_EVIDENCE` clarification loops, added report withdrawal, enforced reviewer search/filtering, auto-logged unverified keyword/category `PotentialMatch` leads (`is_verified_ownership=False`), protected claim evidence attachments (`403` to unauthorized users), isolated `Security Officer` visibility to assigned escalated claims, and required `ItemHandover` before `CLOSED_RETURNED`.

---

## Entry 06 — Queue-Isolated Facility Ticketing, 9-Role KPI Workbenches & SRS Automated Test Suite
- **Contributors:**
  - **Abdullah Al Shahriar Shobuj (`@Shahriar-786`):** `apps/library/tests.py` (`TC-LIB-001..010`), `apps/forecasting/tests.py` (`TC-ML-001..003`)
  - **Md Alamin (`@alaminbdf`):** `apps/facilities/` (`TC-UT-001..005`), `apps/dashboards/` (9 role-scoped KPI dashboards, Chart.js analytics, audited CSV exports, `seed_demo_data.py`), `apps/accounts/tests.py` (`TC-ADM-001`), `apps/lost_found/tests.py` (`TC-LF-001..005`), `apps/dashboards/tests.py`, `README.md`, `CONTRIBUTION_JOURNAL.md`
- **Engineering Notes:** Enforced server-side `IT_STAFF` (`EQUIPMENT`) vs. `UTILITY_STAFF` (`FACILITY`) queue and assignee locking, staff assignment accept/reject, student `NEEDS_INFO` replies, role-appropriate KPI dashboards across all 9 roles, audited CSV exports, and comprehensive automated verification across all 24 SRS test scenarios.
