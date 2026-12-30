"""Staff-only inventory, follow-up and Pulse outreach endpoints."""

from datetime import timedelta
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from founder_tools import portfolio
from founder_tools.portfolio_models import PortfolioAssignment, PortfolioFollowUp, PortfolioInteraction
from organizations.models import Organization
from roo.models import PointsAdmin
from roo.permissions import MLAI_ADMIN_ROLES

from .staff_console_views import StaffConsoleView
from .mentoring_views import mentoring_admin_level


class PortfolioView(StaffConsoleView):
    """Apply the established startup staff gate and private response policy."""

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response


class SecurityScansView(PortfolioView):
    """Startup staff can read count history, never the underlying reports."""

    def get(self, request):
        from .startup_scan_counts import CountsUnavailable, scan_page

        offset = int(request.query_params.get("offset", "0"))
        if offset < 0 or offset > 2147483647:
            raise ValueError("Invalid offset")
        try:
            return Response(scan_page(offset))
        except CountsUnavailable:
            return Response({"detail": "Security scan counts are unavailable."}, status=503)


class ListView(PortfolioView):
    def get(self, request):
        return Response(portfolio.list_page(request.query_params, actor=request.user, mentoring_access=mentoring_admin_level(request) == "edit"))


class TrendsView(PortfolioView):
    def get(self, request):
        return Response(portfolio.trends(milestone=request.query_params.get("milestone", "pulse")))


class DetailView(PortfolioView):
    def get(self, request, organization_id):
        row = portfolio.detail(organization_id, mentoring_access=mentoring_admin_level(request) == "edit")
        admins = PointsAdmin.objects.filter(is_active=True, role__in=MLAI_ADMIN_ROLES).values("user_id")
        staff = get_user_model().objects.filter(is_active=True, is_staff=True).filter(
            Q(is_superuser=True) | Q(pk__in=admins),
        ).order_by("pk")
        return Response({
            **portfolio.public_row(row),
            "assignees": [{"id": user.pk, "name": user.full_name or user.email} for user in staff],
        })


class TimelineView(PortfolioView):
    def get(self, request, organization_id):
        return Response(portfolio.timeline(
            portfolio.detail(organization_id),
            before=request.query_params.get("before"),
            kind=request.query_params.get("kind"),
        ))


class FollowUpView(PortfolioView):
    def patch(self, request, organization_id):
        row = portfolio.detail(organization_id)
        data = request.data
        if not isinstance(data, dict):
            raise ValueError("Expected an object")
        action = data.get("action")
        version = data.get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            raise ValueError("Invalid version")
        now = timezone.now()
        with transaction.atomic():
            Organization.objects.select_for_update().get(pk=organization_id)
            if action == "assign":
                assignment, _ = PortfolioAssignment.objects.get_or_create(organization_id=organization_id)
                if assignment.version != version:
                    return Response({"reason": "stale_version"}, status=409)
                user_id = data.get("assignee")
                assignee = None
                if user_id is not None:
                    from roo.permissions import is_mlai_admin_user
                    assignee = get_user_model().objects.filter(pk=user_id, is_active=True, is_staff=True).first()
                    if not assignee or not is_mlai_admin_user(assignee):
                        raise ValueError("Invalid assignee")
                assignment.assignee = assignee
                assignment.version += 1
                assignment.save(update_fields=["assignee", "version"])
                label = f"Assigned to {assignee.full_name or assignee.email}" if assignee else "Cleared staff assignment"
            elif action in {"done", "snooze"}:
                episode = data.get("episode")
                if not any(item["episode"] == episode for item in row["queues"]):
                    return Response({"reason": "reason_changed"}, status=409)
                followup, _ = PortfolioFollowUp.objects.get_or_create(organization_id=organization_id, episode=episode)
                if followup.version != version:
                    return Response({"reason": "stale_version"}, status=409)
                followup.state = action
                followup.snoozed_until = now + timedelta(days=7) if action == "snooze" else None
                followup.version += 1
                followup.save(update_fields=["state", "snoozed_until", "version"])
                label = "Snoozed a follow-up for seven days" if action == "snooze" else "Completed a follow-up"
            else:
                raise ValueError("Invalid action")
            PortfolioInteraction.objects.create(
                organization_id=organization_id, actor=request.user, kind="follow_up", text=label, occurred_at=now,
            )
        return Response({"status": "saved"})


class InteractionView(PortfolioView):
    def post(self, request, organization_id):
        if not Organization.objects.filter(pk=organization_id).exists():
            raise Organization.DoesNotExist
        if not isinstance(request.data, dict):
            raise ValueError("Expected an object")
        key = UUID(str(request.data.get("idempotencyKey", "")))
        kind = request.data.get("kind")
        channel = request.data.get("channel", "") if kind == "contact" else ""
        raw = request.data.get("text", "")
        if not isinstance(raw, str) or len(raw) > 2000 or (
            kind == "note" and not raw.strip()
        ) or kind not in {"note", "contact"} or (kind == "contact" and channel not in {"email", "chat", "phone", "meeting", "other"}):
            raise ValueError("Invalid interaction")
        item, created = PortfolioInteraction.objects.get_or_create(
            organization_id=organization_id, key=key,
            defaults={"kind": kind, "channel": channel, "text": raw.strip(), "actor": request.user, "occurred_at": timezone.now()},
        )
        if not created and (item.kind, item.channel, item.text, item.actor_id) != (kind, channel, raw.strip(), request.user.pk):
            return Response({"reason": "idempotency_conflict"}, status=409)
        return Response({"status": "saved"})


class ReminderPreviewView(PortfolioView):
    def post(self, request):
        from startup_updates.portfolio_reminders import preview
        if not isinstance(request.data, dict):
            raise ValueError("Expected an object")
        return Response(preview(request.user, request.data, mentoring_access=mentoring_admin_level(request) == "edit"))


class ReminderConfirmView(PortfolioView):
    def post(self, request):
        from startup_updates.portfolio_reminders import confirm
        if not request.user.has_perm("founder_tools.add_portfolioreminder"):
            raise PermissionDenied()
        if not isinstance(request.data, dict) or not isinstance(request.data.get("token"), str):
            raise ValueError("Expected a preview token")
        return Response(confirm(request.user, request.data["token"]))


class ReminderStatusView(PortfolioView):
    def get(self, request, batch):
        from startup_updates.portfolio_reminders import batch_status
        return Response(batch_status(request.user, batch))
