# CampusHub — Centralized Campus Service Management System

> **Academic Capstone Prototype** modelled in the operational context of **Daffodil International University (DIU)**. This system uses clearly labeled synthetic prototype data alongside anonymized operational aggregates and is **not** an official DIU production system. Per Software Requirements Specification (SRS) scope boundaries, **there is no Faculty role** and **Locker registration/management is excluded**.

**Team & Maintainers**
- **Abdullah Al Shahriar Shobuj** ([@Shahriar-786](https://github.com/Shahriar-786)) — Library Seat & Group Reservation Engine, Concurrency & Anti-Proxy Controls, Staff/Supervisor Operations Console, Hybrid ML Demand Forecasting
- **Md Alamin** ([@alaminbdf](https://github.com/alaminbdf)) — Custom UUID User & 9-Role RBAC, Email OTP Auth, Immutable Audit & Cross-Module Notifications, Lost & Found Verification, Queue-Isolated Facility Ticketing, IT Ops & Role Dashboards

---

## 1. Architecture & Codebase Layout

- **Framework & Runtime:** Django 5.2 LTS (`campushub/settings.py`, `campushub/urls.py`, `campushub/wsgi.py`), SQLite locally / PostgreSQL via `dj-database-url`, WhiteNoise static serving, Gunicorn.
- **Frontend:** Server-rendered Django Templates + Bootstrap 5.3 + Bootstrap Icons + Chart.js (`templates/base.html`) + procedural 3D Isometric SVG Library Floorplan (`templates/library/index.html`).
- **Machine Learning:** `pandas` + `scikit-learn` (`RandomForestRegressor`) time-aware 80/20 holdout pipeline evaluated against a weekday-slot historical mean naive baseline (`apps/forecasting/ml_pipeline.py`).
- **6 Modular Django Apps (`apps/`):**
  1. `apps.accounts` — Custom UUID `User` (`institutional_id`, `email_verified`, `OperationalRole` with exact 9 roles), `@diu.edu.bd` registration & password-reset OTP (`EmailVerificationOTP`), append-only `AuditEvent` (`log_audit`), `Notification` (`notify_user`), `SystemPolicy`, `TechnicalIncident`, and `@role_required` RBAC decorator.
  2. `apps.library` — `LibraryZone`, `LibrarySeat`, `LibrarySession`, `SeatClosure`, `BookingPolicy`, `Reservation` (with `invite_expires_at`), `AttendeeSessionAllocation` (deterministic `User -> LibrarySession -> LibrarySeat` row locking, multi-attendee consent, anti-proxy `A↔B` guard, reservation modification, anti-manipulation cancel/rebook cap, two-stage no-show release & hold exceptions, supervisor audited override).
  3. `apps.lost_found` — `LostFoundReport` (`public_summary` vs. restricted `private_details` + validated attachments), `PotentialMatch` (`is_verified_ownership=False`, manual + automated keyword/category lead suggestions), `OwnershipClaim` (restricted proof files + security escalation), `ItemHandover`, and `LostFoundTransition`.
  4. `apps.facilities` — `FacilityTicket` and `TicketTransition` with strict `IT_STAFF` (`EQUIPMENT`) vs. `UTILITY_STAFF` (`FACILITY`) queue & assignee isolation, accept/reject assignment, student `NEEDS_INFO` clarification loop, reopen tracking, and validated attachments.
  5. `apps.forecasting` — `ForecastRun` and `ForecastPrediction` hybrid pipeline blending anonymized `(zone_id, date, slot_order)` booking counts with labeled synthetic baseline history when real operational days are `< 14`.
  6. `apps.dashboards` — 9 role-scoped KPI workbenches (`/`), RBAC-checked & audited CSV exports (`/export/<report_kind>/`), `/health/` probe, and idempotent `seed_demo_data` command.

---

## 2. Role-Based Usage Guide (Exact 9 Operational Roles)

Run `python manage.py migrate` and `python manage.py seed_demo_data`, then sign in at `/accounts/login/` using either the **Institutional ID** or **Username** below (all seeded demo accounts share password **`CampusHub@2026`**):

| # | Operational Role | Institutional ID | Username | Primary Routes & Capabilities |
|---|---|---|---|---|
| 1 | **Student** | `STU-2026-001`<br>`STU-2026-002`<br>`STU-2026-003` | `student1`<br>`student2`<br>`student3` | Browse 3D seat availability (`/library/`), inspect **ML Library Demand Forecasting & Low-Crowd Study Planner** (`/forecasting/`), create individual or multi-student group bookings, accept/decline expiring invites, self check-in, modify/cancel reservations, file/clarify/withdraw Lost & Found reports & claims (`/lost-found/`), and submit/clarify/reopen Facility/Equipment tickets (`/facilities/`). |
| 2 | **Library Staff** | `LIB-STAFF-01` | `libstaff` | Inspect daily schedule & attendee roster (`/library/`), perform staff check-ins, place late-arrival hold exceptions, run two-stage no-show identification & seat release sweeps, and close/reopen seats or zones with conflict detection. Read-only access to `/forecasting/`. |
| 3 | **Library Supervisor** | `LIB-SUP-01` | `libsuper` | All Library Staff capabilities plus audited supervisor quota overrides (`/library/`), delegated Library Booking Policy configuration (`/accounts/admin/policies/`), triggering ML forecast retraining (`/forecasting/`), and exporting library utilization/audit CSVs. |
| 4 | **Lost & Found Reviewer** | `LF-REV-01` | `lfreviewer` | Search/filter & screen submitted reports (`/lost-found/`), inspect restricted `private_details` and proof attachments, review auto-suggested `PotentialMatch` leads, verify/reject/request-proof/escalate `OwnershipClaim`s, and record `ItemHandover` before closing cases. |
| 5 | **Security Officer** | `SEC-OFF-01` | `security` | Strictly zero-leakage access (`/lost-found/` and `/`) to **only** disputed `OwnershipClaim`s explicitly escalated and assigned to them, plus verified custody handovers. |
| 6 | **IT Staff** | `IT-STAFF-01` | `itstaff` | Accept/reject/resolve tickets strictly in the `EQUIPMENT` queue (`/facilities/`), monitor DB latency/integrity, manage `TechnicalIncident`s & security escalations, export prototype JSON snapshots (`/accounts/ops/health/`), and trigger ML forecasts (`/forecasting/`). |
| 7 | **Utility Staff** | `UT-STAFF-01` | `utility` | Accept/reject, request clarification, log repair notes/attachments, and resolve tickets strictly in the `FACILITY` maintenance queue (`/facilities/`). |
| 8 | **Management Officer** | `MGT-OFF-01` | `manager` | View privacy-safe aggregate cross-module KPIs, Chart.js utilization vs. demand analytics, and recurring fault hotspots (`/`), triage/assign facility tickets across queues (`/facilities/`), inspect `/forecasting/`, and export audited KPI/utilization CSVs. |
| 9 | **System Administrator** | `ADM-SYS-01` | `sysadmin` | Provision accounts across all 9 roles and manage active status with last-admin lockout protection (`/accounts/admin/users/`), configure both Library and System policies (`/accounts/admin/policies/`), access IT Ops & backups (`/accounts/ops/health/`), and export immutable audit trails. |

---

## 3. Local Setup, Seeding & Automated Test Suite

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Apply migrations & seed idempotent demo data
python manage.py migrate
python manage.py seed_demo_data

# 3. Run the full SRS automated test suite (Django test runner or pytest)
python manage.py test
pytest -q

# 4. Start local development server
python manage.py runserver
```

---

## 4. Free Deployment Blueprint (`render.yaml` + `build.sh`)

1. Provision a free serverless PostgreSQL database (e.g., **Neon** in Singapore) and copy `DATABASE_URL`.
2. Deploy to **Render Free Web Service** using `render.yaml` (`buildCommand: bash build.sh`, `healthCheckPath: /health/`).
3. Configure `DATABASE_URL` and optional OTP email credentials (`BREVO_API_KEY` or `EMAIL_HOST_USER` + `EMAIL_HOST_PASSWORD`, `DEFAULT_FROM_EMAIL`). Render automatically runs `bash build.sh` (`collectstatic`, `migrate`, `seed_demo_data`) and serves `campushub.wsgi:application` via Gunicorn.
