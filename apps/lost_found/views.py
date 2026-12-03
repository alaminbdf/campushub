from __future__ import annotations

import os
import re
import uuid
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.models import OperationalRole, User, log_audit, notify_user
from apps.accounts.permissions import role_required
from apps.accounts.validators import validate_supporting_file
from apps.lost_found.models import (
    ItemHandover,
    LostFoundReport,
    LostFoundTransition,
    OwnershipClaim,
    PotentialMatch,
)

_STOP_WORDS = {
    "the",
    "and",
    "for",
    "with",
    "near",
    "from",
    "lost",
    "found",
    "item",
    "room",
    "floor",
    "desk",
    "zone",
    "area",
}


def _extract_tokens(*texts: str) -> set[str]:
    tokens: set[str] = set()
    for txt in texts:
        for word in re.findall(r"[a-z0-9]{3,}", (txt or "").lower()):
            if word not in _STOP_WORDS:
                tokens.add(word)
    return tokens


def auto_suggest_potential_matches(
    report: LostFoundReport, *, actor: User | None = None
) -> list[PotentialMatch]:
    """
    Automatically pairs active/submitted LOST and FOUND items sharing category + overlapping
    keywords/location as UNVERIFIED PotentialMatch leads (FR-LF-06, BR-LF-01).
    Never exposes private_details or bypasses ownership verification.
    """
    eligible_statuses = {LostFoundReport.Status.SUBMITTED, LostFoundReport.Status.ACTIVE}
    if report.status not in eligible_statuses:
        return []

    counterpart_type = (
        LostFoundReport.ReportType.FOUND
        if report.report_type == LostFoundReport.ReportType.LOST
        else LostFoundReport.ReportType.LOST
    )
    candidates = LostFoundReport.objects.select_related("reporter").filter(
        report_type=counterpart_type,
        item_category__iexact=report.item_category.strip(),
        status__in=eligible_statuses,
    )

    my_tokens = _extract_tokens(report.public_summary, report.location)
    created_matches: list[PotentialMatch] = []

    for cand in candidates:
        cand_tokens = _extract_tokens(cand.public_summary, cand.location)
        overlap = sorted(my_tokens & cand_tokens)
        if not overlap:
            continue

        lost_rep = report if report.report_type == LostFoundReport.ReportType.LOST else cand
        found_rep = cand if report.report_type == LostFoundReport.ReportType.LOST else report
        rationale = (
            f"Auto-suggested lead: matching '{report.item_category}' + keywords "
            f"({', '.join(overlap[:4])}) — UNVERIFIED LEAD, NOT PROOF OF OWNERSHIP."
        )[:255]

        match, created = PotentialMatch.objects.get_or_create(
            lost_report=lost_rep,
            found_report=found_rep,
            defaults={"rationale": rationale},
        )
        if created:
            created_matches.append(match)
            log_audit(
                actor=actor,
                module="lost_found",
                action="AUTO_POTENTIAL_MATCH_SUGGESTED",
                target_type="PotentialMatch",
                target_id=match.id,
                reason=rationale,
            )
            notify_user(
                recipient=lost_rep.reporter,
                module="lost_found",
                title="Unverified Potential Match Lead Logged",
                message=(
                    f"An unverified found-item lead ('{found_rep.public_summary}') may relate to your "
                    f"lost report. Submit a formal Ownership Claim with proof on Lost & Found."
                ),
                link_url="/lost-found/",
            )
    return created_matches


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.LF_REVIEWER,
    OperationalRole.SECURITY_OFFICER,
    OperationalRole.MANAGEMENT_OFFICER,
)
def index_view(request: HttpRequest) -> HttpResponse:
    user = request.user
    q = request.GET.get("q", "").strip()
    filter_type = request.GET.get("report_type", "").strip()
    filter_cat = request.GET.get("category", "").strip()
    filter_status = request.GET.get("status", "").strip()

    if user.role == OperationalRole.STUDENT:
        my_reports = (
            LostFoundReport.objects.filter(reporter=user)
            .prefetch_related("transitions__actor")
        )
        # Privacy (FR-LF-12): students only see public_summary of active found items, never private_details
        active_found_items = LostFoundReport.objects.filter(
            report_type=LostFoundReport.ReportType.FOUND,
            status=LostFoundReport.Status.ACTIVE,
        )
        claims = (
            OwnershipClaim.objects.select_related("found_report")
            .prefetch_related("transitions__actor")
            .filter(claimant=user)
        )
        all_reports = []
        matches = PotentialMatch.objects.select_related("lost_report", "found_report").filter(
            lost_report__reporter=user
        )
    elif user.role == OperationalRole.SECURITY_OFFICER:
        # Scoped access: Security Officer sees ONLY escalated cases assigned to them
        my_reports = []
        active_found_items = []
        all_reports = []
        matches = []
        claims = (
            OwnershipClaim.objects.select_related("found_report", "claimant", "reviewer")
            .prefetch_related("transitions__actor")
            .filter(assigned_security_officer=user)
        )
    else:
        my_reports = []
        active_found_items = LostFoundReport.objects.filter(
            report_type=LostFoundReport.ReportType.FOUND,
            status=LostFoundReport.Status.ACTIVE,
        )
        reports_qs = LostFoundReport.objects.select_related("reporter").prefetch_related(
            "transitions__actor"
        )
        if q:
            reports_qs = reports_qs.filter(
                Q(public_summary__icontains=q)
                | Q(location__icontains=q)
                | Q(item_category__icontains=q)
                | Q(reporter__institutional_id__icontains=q)
            )
        if filter_type in {c[0] for c in LostFoundReport.ReportType.choices}:
            reports_qs = reports_qs.filter(report_type=filter_type)
        if filter_cat:
            reports_qs = reports_qs.filter(item_category__iexact=filter_cat)
        if filter_status in {c[0] for c in LostFoundReport.Status.choices}:
            reports_qs = reports_qs.filter(status=filter_status)

        all_reports = list(reports_qs)
        matches = PotentialMatch.objects.select_related("lost_report", "found_report").all()
        claims = (
            OwnershipClaim.objects.select_related(
                "found_report", "claimant", "reviewer", "assigned_security_officer"
            )
            .prefetch_related("transitions__actor")
            .all()
        )

    categories = sorted(
        set(LostFoundReport.objects.values_list("item_category", flat=True))
    )

    context = {
        "my_reports": my_reports,
        "active_found_items": active_found_items,
        "all_reports": all_reports,
        "lost_reports": LostFoundReport.objects.exclude(
            status__in=[LostFoundReport.Status.REJECTED, LostFoundReport.Status.WITHDRAWN]
        ).filter(report_type=LostFoundReport.ReportType.LOST),
        "found_reports": LostFoundReport.objects.exclude(
            status__in=[LostFoundReport.Status.REJECTED, LostFoundReport.Status.WITHDRAWN]
        ).filter(report_type=LostFoundReport.ReportType.FOUND),
        "matches": matches,
        "claims": claims,
        "categories": categories,
        "report_statuses": LostFoundReport.Status.choices,
        "q": q,
        "filter_type": filter_type,
        "filter_cat": filter_cat,
        "filter_status": filter_status,
        "security_officers": User.objects.filter(
            role=OperationalRole.SECURITY_OFFICER, is_active=True
        ),
    }
    return render(request, "lost_found/index.html", context)


@require_POST
@role_required(OperationalRole.STUDENT)
def submit_report_view(request: HttpRequest) -> HttpResponse:
    uploaded = request.FILES.get("attachment")
    try:
        validate_supporting_file(uploaded)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
        return redirect("lost_found:index")

    with transaction.atomic():
        report = LostFoundReport.objects.create(
            reporter=request.user,
            report_type=request.POST["report_type"],
            item_category=request.POST["item_category"].strip(),
            public_summary=request.POST["public_summary"].strip(),
            private_details=request.POST["private_details"].strip(),
            location=request.POST["location"].strip(),
            attachment=uploaded,
        )
        LostFoundTransition.objects.create(
            report=report,
            from_status="NEW",
            to_status=report.status,
            actor=request.user,
            note="Initial report submitted by student.",
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action="REPORT_SUBMITTED",
            target_type="LostFoundReport",
            target_id=report.id,
            metadata={"type": report.report_type, "has_attachment": bool(uploaded)},
        )
        auto_matches = auto_suggest_potential_matches(report, actor=request.user)

    extra = (
        f" ({len(auto_matches)} unverified potential match lead(s) auto-logged.)"
        if auto_matches
        else ""
    )
    messages.success(
        request,
        f"{report.get_report_type_display()} report submitted for reviewer screening.{extra}",
    )
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.STUDENT)
def resubmit_report_view(request: HttpRequest, report_id: uuid.UUID) -> HttpResponse:
    report = get_object_or_404(LostFoundReport, id=report_id)
    if report.reporter_id != request.user.id:
        raise PermissionDenied("You may only update your own Lost & Found report.")
    if report.status != LostFoundReport.Status.NEEDS_INFO:
        messages.error(request, "Only reports awaiting clarification can be resubmitted.")
        return redirect("lost_found:index")

    uploaded = request.FILES.get("attachment")
    try:
        validate_supporting_file(uploaded)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
        return redirect("lost_found:index")

    with transaction.atomic():
        old_status = report.status
        report.public_summary = request.POST.get("public_summary", report.public_summary).strip()
        report.private_details = request.POST.get("private_details", report.private_details).strip()
        report.location = request.POST.get("location", report.location).strip()
        if uploaded:
            report.attachment = uploaded
        report.status = LostFoundReport.Status.SUBMITTED
        report.save()

        note = request.POST.get("clarification_note", "Updated details & resubmitted by reporter.").strip()
        LostFoundTransition.objects.create(
            report=report,
            from_status=old_status,
            to_status=report.status,
            actor=request.user,
            note=note,
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action="REPORT_RESUBMITTED",
            target_type="LostFoundReport",
            target_id=report.id,
            reason=note,
        )
        auto_suggest_potential_matches(report, actor=request.user)

    messages.success(request, "Clarification submitted — report returned to reviewer screening queue.")
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.STUDENT)
def withdraw_report_view(request: HttpRequest, report_id: uuid.UUID) -> HttpResponse:
    report = get_object_or_404(LostFoundReport, id=report_id)
    if report.reporter_id != request.user.id:
        raise PermissionDenied("You may only withdraw your own Lost & Found report.")
    if report.status in {LostFoundReport.Status.CLOSED_RETURNED, LostFoundReport.Status.WITHDRAWN}:
        messages.error(request, "This report is already closed or withdrawn.")
        return redirect("lost_found:index")

    reason = request.POST.get("reason", "").strip() or "Withdrawn by reporting student"
    with transaction.atomic():
        old_status = report.status
        report.status = LostFoundReport.Status.WITHDRAWN
        report.save(update_fields=["status", "updated_at"])
        LostFoundTransition.objects.create(
            report=report,
            from_status=old_status,
            to_status=report.status,
            actor=request.user,
            note=reason,
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action="REPORT_WITHDRAWN",
            target_type="LostFoundReport",
            target_id=report.id,
            reason=reason,
        )
    messages.info(request, "Report withdrawn.")
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.LF_REVIEWER)
def review_report_view(request: HttpRequest, report_id: uuid.UUID) -> HttpResponse:
    report = get_object_or_404(LostFoundReport.objects.select_related("reporter"), id=report_id)
    new_status = request.POST["status"]
    if new_status not in {
        LostFoundReport.Status.ACTIVE,
        LostFoundReport.Status.NEEDS_INFO,
        LostFoundReport.Status.REJECTED,
    }:
        messages.error(request, "Invalid review outcome.")
        return redirect("lost_found:index")

    with transaction.atomic():
        old_status = report.status
        report.status = new_status
        report.reviewer_note = request.POST.get("reviewer_note", "").strip()
        report.save(update_fields=["status", "reviewer_note", "updated_at"])

        LostFoundTransition.objects.create(
            report=report,
            from_status=old_status,
            to_status=new_status,
            actor=request.user,
            note=report.reviewer_note or f"Reviewed as {report.get_status_display()}",
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action="REPORT_REVIEWED",
            target_type="LostFoundReport",
            target_id=report.id,
            reason=report.reviewer_note,
            metadata={"from": old_status, "new_status": new_status},
        )
        notify_user(
            recipient=report.reporter,
            module="lost_found",
            title=f"Lost & Found Report: {report.get_status_display()}",
            message=(
                f"Your {report.get_report_type_display().lower()} report ('{report.public_summary}') is now "
                f"{report.get_status_display()}. {report.reviewer_note}"
            ).strip(),
            link_url="/lost-found/",
        )
        if new_status == LostFoundReport.Status.ACTIVE:
            auto_suggest_potential_matches(report, actor=request.user)

    messages.success(request, f"Report marked as {report.get_status_display()}.")
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.LF_REVIEWER)
def suggest_match_view(request: HttpRequest) -> HttpResponse:
    lost_report = get_object_or_404(
        LostFoundReport.objects.select_related("reporter"),
        id=request.POST["lost_report_id"],
        report_type=LostFoundReport.ReportType.LOST,
    )
    found_report = get_object_or_404(
        LostFoundReport,
        id=request.POST["found_report_id"],
        report_type=LostFoundReport.ReportType.FOUND,
    )
    rationale = (
        request.POST.get("rationale", "").strip()
        or "Matching category/location — UNVERIFIED lead only"
    )
    match, created = PotentialMatch.objects.get_or_create(
        lost_report=lost_report,
        found_report=found_report,
        defaults={"rationale": rationale},
    )
    log_audit(
        actor=request.user,
        module="lost_found",
        action="POTENTIAL_MATCH_RECORDED",
        target_type="PotentialMatch",
        target_id=match.id,
        reason=rationale,
    )
    if created:
        notify_user(
            recipient=lost_report.reporter,
            module="lost_found",
            title="Potential Lost & Found Lead (Unverified)",
            message=(
                f"Reviewer logged an unverified lead ('{found_report.public_summary}') for your lost item. "
                f"Submit an Ownership Claim with proof to verify ownership."
            ),
            link_url="/lost-found/",
        )
    messages.info(
        request,
        "Potential match logged (explicitly unverified — ownership claim still required).",
    )
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.STUDENT)
def submit_claim_view(request: HttpRequest) -> HttpResponse:
    found_report = get_object_or_404(
        LostFoundReport,
        id=request.POST["found_report_id"],
        report_type=LostFoundReport.ReportType.FOUND,
        status=LostFoundReport.Status.ACTIVE,
    )
    evidence_file = request.FILES.get("evidence_file")
    try:
        validate_supporting_file(evidence_file)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
        return redirect("lost_found:index")

    with transaction.atomic():
        claim = OwnershipClaim.objects.create(
            found_report=found_report,
            claimant=request.user,
            evidence_description=request.POST["evidence_description"].strip(),
            evidence_file=evidence_file,
        )
        LostFoundTransition.objects.create(
            claim=claim,
            from_status="NEW",
            to_status=claim.status,
            actor=request.user,
            note="Ownership claim submitted with supporting proof.",
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action="OWNERSHIP_CLAIM_SUBMITTED",
            target_type="OwnershipClaim",
            target_id=claim.id,
            metadata={"has_evidence_file": bool(evidence_file)},
        )
        for rev in User.objects.filter(role=OperationalRole.LF_REVIEWER, is_active=True):
            notify_user(
                recipient=rev,
                module="lost_found",
                title="New Ownership Claim Submitted",
                message=f"Claim filed by {request.user.institutional_id} for '{found_report.public_summary}'.",
                link_url="/lost-found/",
            )

    messages.success(request, "Ownership claim submitted for reviewer verification.")
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.STUDENT)
def resubmit_claim_view(request: HttpRequest, claim_id: uuid.UUID) -> HttpResponse:
    claim = get_object_or_404(OwnershipClaim.objects.select_related("found_report"), id=claim_id)
    if claim.claimant_id != request.user.id:
        raise PermissionDenied("You may only update your own ownership claim.")
    if claim.status != OwnershipClaim.ClaimStatus.NEEDS_EVIDENCE:
        messages.error(request, "Only claims requesting additional evidence can be resubmitted.")
        return redirect("lost_found:index")

    additional_proof = request.POST.get("additional_evidence", "").strip()
    evidence_file = request.FILES.get("evidence_file")
    if not additional_proof and not evidence_file:
        messages.error(request, "Provide additional proof details or upload a supporting file.")
        return redirect("lost_found:index")

    try:
        validate_supporting_file(evidence_file)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
        return redirect("lost_found:index")

    with transaction.atomic():
        old_status = claim.status
        if additional_proof:
            claim.evidence_description = (
                f"{claim.evidence_description}\n[Additional Proof]: {additional_proof}"
            )
        if evidence_file:
            claim.evidence_file = evidence_file
        claim.status = OwnershipClaim.ClaimStatus.PENDING
        claim.save()

        LostFoundTransition.objects.create(
            claim=claim,
            from_status=old_status,
            to_status=claim.status,
            actor=request.user,
            note=additional_proof or "Uploaded supporting evidence file.",
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action="CLAIM_EVIDENCE_RESUBMITTED",
            target_type="OwnershipClaim",
            target_id=claim.id,
            reason=additional_proof,
        )
        for rev in User.objects.filter(role=OperationalRole.LF_REVIEWER, is_active=True):
            notify_user(
                recipient=rev,
                module="lost_found",
                title="Additional Claim Proof Submitted",
                message=f"{request.user.institutional_id} supplied additional proof for '{claim.found_report.public_summary}'.",
                link_url="/lost-found/",
            )

    messages.success(request, "Additional proof submitted — claim returned to Pending Verification.")
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.LF_REVIEWER, OperationalRole.SECURITY_OFFICER)
def decide_claim_view(request: HttpRequest, claim_id: uuid.UUID) -> HttpResponse:
    claim = get_object_or_404(
        OwnershipClaim.objects.select_related("found_report", "claimant"), id=claim_id
    )
    if (
        request.user.role == OperationalRole.SECURITY_OFFICER
        and claim.assigned_security_officer_id != request.user.id
    ):
        raise PermissionDenied("Security Officers may only update assigned escalated cases.")

    decision = request.POST["decision"]
    reason = request.POST.get("reason", "").strip()
    old_status = claim.status

    if decision == "verify":
        claim.status = OwnershipClaim.ClaimStatus.VERIFIED
    elif decision == "needs_evidence":
        claim.status = OwnershipClaim.ClaimStatus.NEEDS_EVIDENCE
    elif decision == "reject":
        claim.status = OwnershipClaim.ClaimStatus.REJECTED
    elif decision == "escalate" and request.user.role == OperationalRole.LF_REVIEWER:
        officer_id = request.POST.get("security_officer_id", "").strip()
        officer = (
            User.objects.filter(
                id=officer_id, role=OperationalRole.SECURITY_OFFICER, is_active=True
            ).first()
            if officer_id
            else User.objects.filter(
                role=OperationalRole.SECURITY_OFFICER, is_active=True
            ).first()
        )
        if not officer:
            messages.error(request, "No active Security Officer configured for escalation.")
            return redirect("lost_found:index")
        claim.status = OwnershipClaim.ClaimStatus.ESCALATED
        claim.assigned_security_officer = officer
        notify_user(
            recipient=officer,
            module="lost_found",
            title="Disputed Ownership Claim Escalated to You",
            message=(
                f"Reviewer {request.user.institutional_id} escalated claim on "
                f"'{claim.found_report.public_summary}'. Reason: {reason}"
            ),
            link_url="/lost-found/",
        )
    else:
        messages.error(request, "Invalid claim decision.")
        return redirect("lost_found:index")

    with transaction.atomic():
        claim.reviewer = claim.reviewer or request.user
        claim.decision_reason = reason
        claim.save()

        LostFoundTransition.objects.create(
            claim=claim,
            from_status=old_status,
            to_status=claim.status,
            actor=request.user,
            note=reason or f"Decision: {claim.get_status_display()}",
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action=f"CLAIM_{claim.status}",
            target_type="OwnershipClaim",
            target_id=claim.id,
            reason=reason,
        )
        notify_user(
            recipient=claim.claimant,
            module="lost_found",
            title=f"Ownership Claim Update: {claim.get_status_display()}",
            message=(
                f"Your claim on '{claim.found_report.public_summary}' is now "
                f"{claim.get_status_display()}. {reason}"
            ).strip(),
            link_url="/lost-found/",
        )

    messages.success(request, f"Claim updated to {claim.get_status_display()}.")
    return redirect("lost_found:index")


@require_POST
@role_required(OperationalRole.LF_REVIEWER, OperationalRole.SECURITY_OFFICER)
def record_handover_view(request: HttpRequest, claim_id: uuid.UUID) -> HttpResponse:
    with transaction.atomic():
        claim = get_object_or_404(
            OwnershipClaim.objects.select_for_update().select_related("found_report", "claimant"),
            id=claim_id,
        )
        if (
            request.user.role == OperationalRole.SECURITY_OFFICER
            and claim.assigned_security_officer_id != request.user.id
        ):
            raise PermissionDenied("Security Officers may only record handovers on assigned cases.")

        if claim.status != OwnershipClaim.ClaimStatus.VERIFIED:
            messages.error(
                request,
                "Cannot record handover: ownership claim must be VERIFIED first (BR-LF-03).",
            )
            return redirect("lost_found:index")

        if hasattr(claim, "handover_record"):
            messages.warning(request, "Handover has already been recorded for this claim.")
            return redirect("lost_found:index")

        note = (
            request.POST.get("verification_note", "").strip()
            or "Verified student ID at service desk"
        )
        handover = ItemHandover.objects.create(
            claim=claim,
            authorized_staff=request.user,
            recipient_verification_note=note,
        )
        old_claim_status = claim.status
        claim.status = OwnershipClaim.ClaimStatus.HANDED_OVER
        claim.save(update_fields=["status", "updated_at"])

        report = claim.found_report
        old_report_status = report.status
        report.status = LostFoundReport.Status.CLOSED_RETURNED
        report.save(update_fields=["status", "updated_at"])

        LostFoundTransition.objects.create(
            claim=claim,
            from_status=old_claim_status,
            to_status=claim.status,
            actor=request.user,
            note=f"Handover completed: {note}",
        )
        LostFoundTransition.objects.create(
            report=report,
            from_status=old_report_status,
            to_status=report.status,
            actor=request.user,
            note=f"Closed after verified handover to {claim.claimant.institutional_id}.",
        )
        log_audit(
            actor=request.user,
            module="lost_found",
            action="ITEM_HANDOVER_RECORDED_AND_CLOSED",
            target_type="ItemHandover",
            target_id=handover.id,
            reason=note,
        )
        notify_user(
            recipient=claim.claimant,
            module="lost_found",
            title="Item Handover Recorded & Case Closed",
            message=(
                f"Handover recorded for '{report.public_summary}'. Verification: {note}."
            ),
            link_url="/lost-found/",
        )
    messages.success(request, "Authorized handover recorded and case closed as returned.")
    return redirect("lost_found:index")


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.LF_REVIEWER,
    OperationalRole.SECURITY_OFFICER,
)
def download_report_attachment_view(
    request: HttpRequest, report_id: uuid.UUID
) -> HttpResponse:
    report = get_object_or_404(LostFoundReport, id=report_id)
    user = request.user
    is_authorized = (
        user.role == OperationalRole.LF_REVIEWER
        or report.reporter_id == user.id
        or (
            user.role == OperationalRole.SECURITY_OFFICER
            and report.claims.filter(assigned_security_officer=user).exists()
        )
    )
    if not is_authorized:
        raise PermissionDenied("Restricted attachment: unauthorized access denied (FR-LF-12).")
    if not report.attachment:
        raise Http404("No attachment uploaded for this report.")
    return FileResponse(
        report.attachment.open("rb"),
        as_attachment=False,
        filename=os.path.basename(report.attachment.name),
    )


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.LF_REVIEWER,
    OperationalRole.SECURITY_OFFICER,
)
def download_claim_evidence_view(
    request: HttpRequest, claim_id: uuid.UUID
) -> HttpResponse:
    claim = get_object_or_404(OwnershipClaim, id=claim_id)
    user = request.user
    is_authorized = (
        user.role == OperationalRole.LF_REVIEWER
        or claim.claimant_id == user.id
        or (
            user.role == OperationalRole.SECURITY_OFFICER
            and claim.assigned_security_officer_id == user.id
        )
    )
    if not is_authorized:
        raise PermissionDenied(
            "Claim evidence is strictly restricted to claimant, L&F Reviewer, and assigned Security Officer."
        )
    if not claim.evidence_file:
        raise Http404("No supporting evidence file uploaded for this claim.")
    return FileResponse(
        claim.evidence_file.open("rb"),
        as_attachment=False,
        filename=os.path.basename(claim.evidence_file.name),
    )
