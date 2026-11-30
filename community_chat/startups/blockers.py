"""One private, optional support answer per company reporting month."""

from django.db import transaction
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from founder_tools.portfolio import CATEGORIES
from founder_tools.portfolio_models import PortfolioBlocker
from organizations.models import Organization
from startup_updates.monthly_groups import requested_month

from .views import ChatStartupAccess


class PulseBlockerView(ChatStartupAccess, APIView):
    """The existing Pulse workspace gate scopes this endpoint to its own company."""

    def _month(self, request):
        month = requested_month(request.query_params.get("month"))
        if not month:
            raise ValidationError({"month": "Choose a reporting month."})
        if not self.company.organization_id:
            raise NotFound("Startup not found.")
        return month

    def get(self, request):
        month = self._month(request)
        answer = PortfolioBlocker.objects.filter(organization_id=self.company.organization_id, month=month).first()
        return Response({"category": answer.category if answer else "", "text": answer.text if answer else ""},
                        headers={"Cache-Control": "private, no-store"})

    @transaction.atomic
    def post(self, request):
        month = self._month(request)
        category, text = request.data.get("category", ""), request.data.get("text", "")
        if not isinstance(category, str) or (category and category not in CATEGORIES):
            raise ValidationError({"category": "Choose a valid category."})
        if not isinstance(text, str) or len(text) > 1000:
            raise ValidationError({"text": "Enter up to 1,000 characters."})
        org_id = self.company.organization_id
        Organization.objects.select_for_update().get(pk=org_id)
        from founder_tools.membership import companies_for_user
        if not companies_for_user(request.user).filter(pk=self.company.pk, organization_id=org_id).exists():
            raise NotFound("Startup not found.")
        PortfolioBlocker.objects.update_or_create(
            organization_id=org_id, month=month,
            defaults={"category": category, "text": text.strip(), "author": request.user},
        )
        return Response({"category": category, "text": text.strip()}, headers={"Cache-Control": "private, no-store"})
