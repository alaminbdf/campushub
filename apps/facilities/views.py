from __future__ import annotations

import os
import uuid
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import FileResponse, Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.accounts.models import OperationalRole, User, log_audit, notify_user
from apps.accounts.permissions import role_required
from apps.accounts.validators import validate_supporting_file
from apps.facilities.models import FacilityTicket, TicketTransition


def _enforce_staff_domain_and_assignee(user: User, ticket: FacilityTicket) -> None:
    """
    Enforces strict queue isolation and assignee locking (UT-03, UT-04 Alt 1.a, TC-UT-003):
    - IT_STAFF handles EQUIPMENT tickets only.
    - UTILITY_STAFF handles FACILITY tickets only.
    - Once assigned to a specific staff member, another staff member in IT/Utility is denied (403).
    - MANAGEMENT_OFFICER and SYSTEM_ADMIN have cross-queue triage & reassignment authority.
    """
    if user.role == OperationalRole.IT_STAFF:
        if ticket.issue_type != FacilityTicket.IssueType.EQUIPMENT:
            raise PermissionDenied("IT Staff can only handle Equipment / Network tickets.")
        if ticket.assigned_to_id is not None and ticket.assigned_to_id != user.id:
            raise PermissionDenied(
                "Only the assigned IT Staff member (or Management/Admin) may update this ticket."
            )
    elif user.role == OperationalRole.UTILITY_STAFF:
        if ticket.issue_type != FacilityTicket.IssueType.FACILITY:
            raise PermissionDenied("Utility Staff can only handle Facility / Maintenance tickets.")
        if ticket.assigned_to_id is not None and ticket.assigned_to_id != user.id:
            raise PermissionDenied(
                "Only the assigned Utility Staff member (or Management/Admin) may update this ticket."
            )
    elif user.role in {OperationalRole.MANAGEMENT_OFFICER, OperationalRole.SYSTEM_ADMIN}:
        return
    else:
        raise PermissionDenied("Unauthorized operational role for staff ticket update.")


def _can_view_ticket_attachment(user: User, ticket: FacilityTicket) -> bool:
    if user.role in {OperationalRole.MANAGEMENT_OFFICER, OperationalRole.SYSTEM_ADMIN}:
        return True
    if user.role == OperationalRole.STUDENT:
        return ticket.reporter_id == user.id
    if user.role == OperationalRole.IT_STAFF:
        return ticket.issue_type == FacilityTicket.IssueType.EQUIPMENT
    if user.role == OperationalRole.UTILITY_STAFF:
        return ticket.issue_type == FacilityTicket.IssueType.FACILITY
    return False


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.UTILITY_STAFF,
    OperationalRole.IT_STAFF,
    OperationalRole.MANAGEMENT_OFFICER,
    OperationalRole.SYSTEM_ADMIN,
)
def index_view(request: HttpRequest) -> HttpResponse:
    user = request.user
    status_filter = request.GET.get("status", "").strip()
    queue_filter = request.GET.get("issue_type", "").strip()

    base_qs = FacilityTicket.objects.select_related("reporter", "assigned_to").prefetch_related(
        "transitions__actor"
    )
    if user.role == OperationalRole.STUDENT:
        tickets_qs = base_qs.filter(reporter=user)
    elif user.role == OperationalRole.IT_STAFF:
        tickets_qs = base_qs.filter(issue_type=FacilityTicket.IssueType.EQUIPMENT)
    elif user.role == OperationalRole.UTILITY_STAFF:
        tickets_qs = base_qs.filter(issue_type=FacilityTicket.IssueType.FACILITY)
    else:
        tickets_qs = base_qs
        if queue_filter in {c[0] for c in FacilityTicket.IssueType.choices}:
            tickets_qs = tickets_qs.filter(issue_type=queue_filter)

    if status_filter in {c[0] for c in FacilityTicket.Status.choices}:
        tickets_qs = tickets_qs.filter(status=status_filter)

    it_staff_pool = list(User.objects.filter(role=OperationalRole.IT_STAFF, is_active=True))
    utility_staff_pool = list(
        User.objects.filter(role=OperationalRole.UTILITY_STAFF, is_active=True)
    )

    context = {
        "tickets": list(tickets_qs),
        "it_staff_pool": it_staff_pool,
        "utility_staff_pool": utility_staff_pool,
        "staff_pool": it_staff_pool + utility_staff_pool,
        "statuses": FacilityTicket.Status.choices,
        "priorities": FacilityTicket.Priority.choices,
        "status_filter": status_filter,
        "queue_filter": queue_filter,
    }
    return render(request, "facilities/index.html", context)


@require_POST
@role_required(OperationalRole.STUDENT)
def submit_ticket_view(request: HttpRequest) -> HttpResponse:
    issue_type = request.POST.get("issue_type", FacilityTicket.IssueType.FACILITY)
    if issue_type not in {c[0] for c in FacilityTicket.IssueType.choices}:
        messages.error(request, "Invalid issue type selected.")
        return redirect("facilities:index")

    uploaded = request.FILES.get("attachment")
    try:
        validate_supporting_file(uploaded)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
        return redirect("facilities:index")

    with transaction.atomic():
        ticket = FacilityTicket.objects.create(
            reporter=request.user,
            issue_type=issue_type,
            category=request.POST["category"].strip(),
            location=request.POST["location"].strip(),
            description=request.POST["description"].strip(),
            attachment=uploaded,
        )
        TicketTransition.objects.create(
            ticket=ticket,
            from_status="NEW",
            to_status=ticket.status,
            actor=request.user,
            note="Ticket submitted by student.",
        )
        log_audit(
            actor=request.user,
            module="facilities",
            action="TICKET_SUBMITTED",
            target_type="FacilityTicket",
            target_id=ticket.id,
            metadata={"issue_type": issue_type, "has_attachment": bool(uploaded)},
        )
    messages.success(request, f"Ticket created (ID: {str(ticket.id)[:8]}).")
    return redirect("facilities:index")


@require_POST
@role_required(OperationalRole.IT_STAFF, OperationalRole.UTILITY_STAFF)
def respond_assignment_view(request: HttpRequest, ticket_id: uuid.UUID) -> HttpResponse:
    """Staff Accept / Reject Assignment workflow (FR-UT-07, UT-04)."""
    with transaction.atomic():
        ticket = get_object_or_404(
            FacilityTicket.objects.select_for_update().select_related("reporter"),
            id=ticket_id,
        )
        _enforce_staff_domain_and_assignee(request.user, ticket)

        if ticket.assigned_to_id != request.user.id:
            raise PermissionDenied("Only the assigned staff member may accept or reject this assignment.")
        if ticket.status != FacilityTicket.Status.ASSIGNED:
            messages.error(request, "Ticket is not currently awaiting assignment acceptance.")
            return redirect("facilities:index")

        decision = request.POST.get("decision", "").strip()
        note = request.POST.get("note", "").strip()
        old_status = ticket.status

        if decision == "accept":
            ticket.status = FacilityTicket.Status.IN_PROGRESS
            ticket.save(update_fields=["status", "updated_at"])
            TicketTransition.objects.create(
                ticket=ticket,
                from_status=old_status,
                to_status=ticket.status,
                actor=request.user,
                note=note or "Assignment accepted; work in progress.",
            )
            log_audit(
                actor=request.user,
                module="facilities",
                action="TICKET_ASSIGNMENT_ACCEPTED",
                target_type="FacilityTicket",
                target_id=ticket.id,
                reason=note,
            )
            notify_user(
                recipient=ticket.reporter,
                module="facilities",
                title="Assigned Technician Started Work",
                message=(
                    f"{request.user.institutional_id} accepted your ticket ({ticket.category} @ {ticket.location}) "
                    f"and moved it to In Progress."
                ),
                link_url="/facilities/",
            )
            messages.success(request, "Assignment accepted — ticket is now In Progress.")
        elif decision == "reject":
            if not note:
                messages.error(request, "Rejecting an assignment requires a documented reason.")
                return redirect("facilities:index")
            ticket.assigned_to = None
            ticket.status = FacilityTicket.Status.UNDER_REVIEW
            ticket.save(update_fields=["assigned_to", "status", "updated_at"])
            TicketTransition.objects.create(
                ticket=ticket,
                from_status=old_status,
                to_status=ticket.status,
                actor=request.user,
                note=f"Assignment rejected: {note}",
            )
            log_audit(
                actor=request.user,
                module="facilities",
                action="TICKET_ASSIGNMENT_REJECTED",
                target_type="FacilityTicket",
                target_id=ticket.id,
                reason=note,
            )
            for mgr in User.objects.filter(
                role=OperationalRole.MANAGEMENT_OFFICER, is_active=True
            ):
                notify_user(
                    recipient=mgr,
                    module="facilities",
                    title="Ticket Assignment Rejected — Reassignment Needed",
                    message=(
                        f"{request.user.institutional_id} declined ticket {ticket.category} @ {ticket.location}: {note}"
                    ),
                    link_url="/facilities/",
                )
            messages.info(request, "Assignment rejected and returned to Under Review for reassignment.")
        else:
            messages.error(request, "Invalid assignment response.")

    return redirect("facilities:index")


@require_POST
@role_required(
    OperationalRole.STUDENT,
    OperationalRole.UTILITY_STAFF,
    OperationalRole.IT_STAFF,
    OperationalRole.MANAGEMENT_OFFICER,
    OperationalRole.SYSTEM_ADMIN,
)
def update_ticket_view(request: HttpRequest, ticket_id: uuid.UUID) -> HttpResponse:
    uploaded = request.FILES.get("attachment")
    try:
        validate_supporting_file(uploaded)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc))
        return redirect("facilities:index")

    with transaction.atomic():
        ticket = get_object_or_404(
            FacilityTicket.objects.select_for_update().select_related("reporter", "assigned_to"),
            id=ticket_id,
        )
        user = request.user
        requested_status = request.POST.get("status", "").strip()
        note = request.POST.get("note", "").strip()
        old_status = ticket.status
        prev_assignee_id = ticket.assigned_to_id

        # Role boundary enforcement (FR-UT-06..12, UT-03, UT-04 Alt 1.a)
        if user.role == OperationalRole.STUDENT:
            if ticket.reporter_id != user.id:
                raise PermissionDenied("You can only interact with your own tickets.")
            if (
                requested_status == FacilityTicket.Status.REOPENED
                and ticket.status == FacilityTicket.Status.RESOLVED
            ):
                if not note:
                    messages.error(request, "Please explain why the resolved issue is being reopened.")
                    return redirect("facilities:index")
                ticket.reopen_count += 1
                new_status = FacilityTicket.Status.REOPENED
            elif ticket.status == FacilityTicket.Status.NEEDS_INFO and requested_status in {
                FacilityTicket.Status.UNDER_REVIEW,
                FacilityTicket.Status.IN_PROGRESS,
                "CLARIFY",
            }:
                if not note and not uploaded:
                    messages.error(
                        request, "Please provide the requested clarification note or attachment."
                    )
                    return redirect("facilities:index")
                new_status = (
                    FacilityTicket.Status.IN_PROGRESS
                    if ticket.assigned_to_id
                    else FacilityTicket.Status.UNDER_REVIEW
                )
            else:
                raise PermissionDenied("Students cannot assign, triage, or resolve facility tickets.")
        else:
            _enforce_staff_domain_and_assignee(user, ticket)

            if requested_status not in {c[0] for c in FacilityTicket.Status.choices}:
                messages.error(request, "Invalid ticket status.")
                return redirect("facilities:index")
            new_status = requested_status

            if new_status == FacilityTicket.Status.RESOLVED and not note:
                messages.error(request, "Resolution requires a documented maintenance note.")
                return redirect("facilities:index")
            if new_status == FacilityTicket.Status.NEEDS_INFO and not note:
                messages.error(
                    request, "Requesting clarification requires a note telling the student what is needed."
                )
                return redirect("facilities:index")

            is_triage_manager = user.role in {
                OperationalRole.MANAGEMENT_OFFICER,
                OperationalRole.SYSTEM_ADMIN,
            }

            if is_triage_manager:
                new_cat = request.POST.get("category", "").strip()
                if new_cat:
                    ticket.category = new_cat

            assignee_id = request.POST.get("assigned_to_id", "").strip()
            if assignee_id:
                assignee = get_object_or_404(User, id=assignee_id, is_active=True)
                expected_role = (
                    OperationalRole.IT_STAFF
                    if ticket.issue_type == FacilityTicket.IssueType.EQUIPMENT
                    else OperationalRole.UTILITY_STAFF
                )
                if assignee.role != expected_role:
                    messages.error(
                        request,
                        f"Queue mismatch: {ticket.get_issue_type_display()} tickets must be assigned to {expected_role.label}.",
                    )
                    return redirect("facilities:index")
                if not is_triage_manager and assignee.id != user.id:
                    raise PermissionDenied(
                        "Only Management Officers or System Administrators may assign tickets to other staff."
                    )
                ticket.assigned_to = assignee
                if new_status in {
                    FacilityTicket.Status.SUBMITTED,
                    FacilityTicket.Status.UNDER_REVIEW,
                } and prev_assignee_id != assignee.id:
                    new_status = FacilityTicket.Status.ASSIGNED

            priority = request.POST.get("priority", "").strip()
            if priority in {p[0] for p in FacilityTicket.Priority.choices}:
                ticket.priority = priority

            if new_status == FacilityTicket.Status.RESOLVED:
                ticket.resolution_notes = note

        ticket.status = new_status
        ticket.save()

        TicketTransition.objects.create(
            ticket=ticket,
            from_status=old_status,
            to_status=new_status,
            actor=user,
            note=note,
            attachment=uploaded,
        )
        log_audit(
            actor=user,
            module="facilities",
            action=f"TICKET_{new_status}",
            target_type="FacilityTicket",
            target_id=ticket.id,
            reason=note,
            metadata={"from": old_status, "to": new_status, "reopen_count": ticket.reopen_count},
        )

        # Scoped notifications (FR-SH-01)
        if ticket.assigned_to and ticket.assigned_to_id != prev_assignee_id and ticket.assigned_to_id != user.id:
            notify_user(
                recipient=ticket.assigned_to,
                module="facilities",
                title=f"New {ticket.get_issue_type_display()} Assigned",
                message=f"[{ticket.priority}] {ticket.category} @ {ticket.location} was assigned to you.",
                link_url="/facilities/",
            )
        if user.role != OperationalRole.STUDENT:
            if new_status in {
                FacilityTicket.Status.ASSIGNED,
                FacilityTicket.Status.NEEDS_INFO,
                FacilityTicket.Status.RESOLVED,
                FacilityTicket.Status.ESCALATED,
            }:
                notify_user(
                    recipient=ticket.reporter,
                    module="facilities",
                    title=f"Ticket Update: {ticket.get_status_display()}",
                    message=(
                        f"Your ticket ({ticket.category} @ {ticket.location}) is now "
                        f"{ticket.get_status_display()}. {note}"
                    ).strip(),
                    link_url="/facilities/",
                )
        else:
            if ticket.assigned_to:
                notify_user(
                    recipient=ticket.assigned_to,
                    module="facilities",
                    title=f"Student Updated Ticket ({ticket.get_status_display()})",
                    message=f"{user.institutional_id} responded on {ticket.category} @ {ticket.location}: {note}",
                    link_url="/facilities/",
                )

    messages.success(request, f"Ticket updated to {ticket.get_status_display()}.")
    return redirect("facilities:index")


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.UTILITY_STAFF,
    OperationalRole.IT_STAFF,
    OperationalRole.MANAGEMENT_OFFICER,
    OperationalRole.SYSTEM_ADMIN,
)
def download_ticket_attachment_view(
    request: HttpRequest, ticket_id: uuid.UUID
) -> HttpResponse:
    ticket = get_object_or_404(FacilityTicket, id=ticket_id)
    if not _can_view_ticket_attachment(request.user, ticket):
        raise PermissionDenied("Not authorized to view this ticket attachment.")
    if not ticket.attachment:
        raise Http404("No attachment uploaded for this ticket.")
    return FileResponse(
        ticket.attachment.open("rb"),
        as_attachment=False,
        filename=os.path.basename(ticket.attachment.name),
    )


@role_required(
    OperationalRole.STUDENT,
    OperationalRole.UTILITY_STAFF,
    OperationalRole.IT_STAFF,
    OperationalRole.MANAGEMENT_OFFICER,
    OperationalRole.SYSTEM_ADMIN,
)
def download_transition_attachment_view(
    request: HttpRequest, transition_id: int
) -> HttpResponse:
    tr = get_object_or_404(TicketTransition.objects.select_related("ticket"), id=transition_id)
    if not _can_view_ticket_attachment(request.user, tr.ticket):
        raise PermissionDenied("Not authorized to view this work-log attachment.")
    if not tr.attachment:
        raise Http404("No attachment uploaded for this transition.")
    return FileResponse(
        tr.attachment.open("rb"),
        as_attachment=False,
        filename=os.path.basename(tr.attachment.name),
    )
