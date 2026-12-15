"""Verified Chat Admin API for Studio sales."""
import re

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.response import Response

from crm.models import Contact
from crm.studio import email, prospecting, services
from crm.studio.access import actor_allowed, assigned_only, can_assign, sales_staff
from crm.studio.models import (
    AccountKind, AccountLifecycle, ContactRole, DealStage, IntakeSource,
    PricingBasis, StudioAccount,
)

from .views import CrmView, paginated


class IntakeInput(serializers.Serializer):
    title = serializers.CharField(max_length=300)
    email = serializers.EmailField(max_length=254)
    contact_name = serializers.CharField(max_length=300, allow_blank=True, default="")
    source = serializers.ChoiceField(choices=IntakeSource.choices)
    summary = serializers.CharField(max_length=5000)
    source_reference = serializers.CharField(max_length=500, allow_blank=True, default="")
    account_id = serializers.UUIDField(allow_null=True, default=None)
    request_key = serializers.UUIDField()


class DealFilters(serializers.Serializer):
    stage = serializers.ChoiceField(choices=DealStage.choices, required=False)
    source = serializers.ChoiceField(choices=IntakeSource.choices, required=False)
    owner_id = serializers.IntegerField(min_value=1, required=False)
    account_id = serializers.UUIDField(required=False)
    q = serializers.CharField(max_length=300, required=False)
    unassigned = serializers.BooleanField(required=False)
    overdue = serializers.BooleanField(required=False)
    my_followups = serializers.BooleanField(required=False)
    closing_this_month = serializers.BooleanField(required=False)


class DealUpdate(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)
    title = serializers.CharField(max_length=300, required=False)
    account_id = serializers.UUIDField(required=False, allow_null=True)
    owner_id = serializers.IntegerField(min_value=1, required=False, allow_null=True)
    next_action = serializers.CharField(max_length=300, required=False, allow_blank=True)
    next_action_on = serializers.DateField(required=False, allow_null=True)
    expected_close_on = serializers.DateField(required=False, allow_null=True)
    budget_amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    budget_currency = serializers.RegexField(r"^(?:[A-Z]{3})?$", required=False, allow_blank=True)
    proposal_amount = serializers.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False, allow_null=True)
    proposal_currency = serializers.RegexField(r"^(?:[A-Z]{3})?$", required=False, allow_blank=True)
    pricing_basis = serializers.ChoiceField(choices=PricingBasis.choices, required=False, allow_blank=True)
    delivery_project_url = serializers.URLField(max_length=500, required=False, allow_blank=True)


class TransitionInput(serializers.Serializer):
    revision = serializers.IntegerField(min_value=1)
    stage = serializers.ChoiceField(choices=DealStage.choices)
    win_reference = serializers.CharField(max_length=500, allow_blank=True, default="")
    loss_reason = serializers.CharField(max_length=500, allow_blank=True, default="")


class NoteInput(serializers.Serializer):
    body = serializers.CharField(max_length=5000)


class AccountInput(serializers.Serializer):
    name = serializers.CharField(max_length=300)
    domain = serializers.CharField(max_length=253, allow_blank=True, default="")
    kind = serializers.ChoiceField(choices=AccountKind.choices)
    lifecycle = serializers.ChoiceField(choices=AccountLifecycle.choices)

    def validate_domain(self, value):
        value = value.lower().rstrip(".")
        if value and not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", value):
            raise serializers.ValidationError("Enter a domain such as example.com.")
        return value


class RoleInput(serializers.Serializer):
    contact_id = serializers.UUIDField()
    role = serializers.ChoiceField(choices=ContactRole.choices)


def validated(serializer, data, **kwargs):
    instance = serializer(data=data, **kwargs)
    instance.is_valid(raise_exception=True)
    return instance.validated_data


def staff_row(user):
    return {"id": user.pk, "name": user.full_name or user.email} if user else None


def contact_row(contact):
    return {"id": contact.pk, "email": contact.email, "name": contact.display_name or f"{contact.first_name} {contact.last_name}".strip()}


def role_row(link):
    return {"id": link.pk, "contact": contact_row(link.contact), "role": link.role}


def account_row(account):
    return {"id": account.pk, "name": account.name, "domain": account.domain, "kind": account.kind, "lifecycle": account.lifecycle}


def deal_row(deal):
    return {
        "id": deal.pk, "title": deal.title, "account": account_row(deal.account) if deal.account else None,
        "owner": staff_row(deal.owner), "stage": deal.stage, "source": deal.source,
        "next_action": deal.next_action, "next_action_on": deal.next_action_on,
        "expected_close_on": deal.expected_close_on, "revision": deal.revision, "created_at": deal.created_at,
    }


def deal_detail(deal):
    return {
        **deal_row(deal),
        "budget_amount": str(deal.budget_amount) if deal.budget_amount is not None else None,
        "budget_currency": deal.budget_currency,
        "proposal_amount": str(deal.proposal_amount) if deal.proposal_amount is not None else None,
        "proposal_currency": deal.proposal_currency, "pricing_basis": deal.pricing_basis,
        "delivery_project_url": deal.delivery_project_url,
        "win_reference": deal.win_reference, "loss_reason": deal.loss_reason, "closed_at": deal.closed_at,
        "transitions": sorted(services.TRANSITIONS[deal.stage]),
        "intake": list(deal.intakes.order_by("created_at", "id").values("source", "source_reference", "summary", "created_at")[:20]),
        "contacts": [role_row(link) for link in deal.contact_roles.select_related("contact").order_by("created_at", "id")],
        "notes": [{"id": note.pk, "body": note.body, "author": staff_row(note.author), "created_at": note.created_at}
                  for note in deal.notes.select_related("author")[:100]],
        "activity": [{"id": event.pk, "kind": event.kind, "changes": event.changes,
                      "actor": staff_row(event.actor), "created_at": event.created_at}
                     for event in deal.activity.select_related("actor")[:100]],
        "emails": email.timeline(deal),
    }


class StudioView(CrmView):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not actor_allowed(request.user):
            raise services.SalesError("studio_access_required", 403)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        return response

    def handle_exception(self, exc):
        if isinstance(exc, services.SalesError):
            return Response({"error": exc.code}, status=exc.status)
        if isinstance(exc, serializers.ValidationError):
            return Response({"error": "invalid_request", "fields": exc.detail}, status=400)
        return super().handle_exception(exc)


class StudioCapabilitiesView(StudioView):
    def get(self, request):
        return Response({
            "can_assign": can_assign(request.user),
            "shared_workspace": not assigned_only(request.user),
        })


class SharedStudioView(StudioView):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if assigned_only(request.user):
            raise services.SalesError("studio_manager_required", 403)


class DealsView(StudioView):
    def get(self, request):
        filters = validated(DealFilters, dict(request.query_params.items()))
        deals = services.deal_queue(request.user, filters)
        return Response(paginated(request, deals, lambda rows: [deal_row(row) for row in rows], with_count=True))

    def post(self, request):
        deal, created = services.create_deal(request.user, validated(IntakeInput, request.data))
        return Response(deal_detail(deal), status=201 if created else 200)


class DealView(StudioView):
    @transaction.atomic
    def get(self, request, deal_id):
        # Keep ownership stable until the complete private projection is read.
        return Response(deal_detail(services.lock_deal(request.user, deal_id)))

    @transaction.atomic
    def patch(self, request, deal_id):
        values = validated(DealUpdate, request.data)
        deal = services.edit_deal(request.user, deal_id, values.pop("revision"), values)
        return Response(deal_detail(deal))


class TransitionView(StudioView):
    @transaction.atomic
    def post(self, request, deal_id):
        values = validated(TransitionInput, request.data)
        deal = services.transition_deal(request.user, deal_id, **values)
        return Response(deal_detail(deal))


class NotesView(StudioView):
    @transaction.atomic
    def post(self, request, deal_id):
        deal = services.lock_deal(request.user, deal_id)
        values = validated(NoteInput, request.data)
        services.add_note(request.user, deal, **values)
        return Response(deal_detail(deal), status=201)


class ProspectSearchInput(serializers.Serializer):
    query = serializers.CharField(min_length=3, max_length=200)


class ProspectImportInput(serializers.Serializer):
    selection = serializers.CharField(max_length=2048)


class ProspectDiscoveryView(SharedStudioView):
    community_chat_throttle_scope = "community_chat_studio_prospecting"

    def get(self, request):
        return Response({"enabled": prospecting.configured()})

    def post(self, request):
        values = validated(ProspectSearchInput, request.data)
        return Response(
            {"results": prospecting.search(request.user, values["query"])},
        )


class ProspectImportView(SharedStudioView):
    def post(self, request):
        values = validated(ProspectImportInput, request.data)
        account, created = prospecting.import_selection(request.user, values["selection"])
        return Response(
            {"account": account_row(account), "created": created},
            status=201 if created else 200,
        )


class AccountsView(SharedStudioView):
    def get(self, request):
        qs = StudioAccount.objects.all()
        if query := request.query_params.get("q", "").strip()[:300]:
            qs = qs.filter(Q(name__icontains=query) | Q(domain__icontains=query))
        for field in ("kind", "lifecycle"):
            if value := request.query_params.get(field):
                qs = qs.filter(**{field: value})
        return Response(paginated(request, qs, lambda rows: [account_row(row) for row in rows]))

    def post(self, request):
        account = services.write_account(request.user, validated(AccountInput, request.data))
        return Response(account_row(account), status=201)


class AccountView(SharedStudioView):
    def get(self, request, account_id):
        account = get_object_or_404(StudioAccount, pk=account_id)
        return Response({
            **account_row(account),
            "contacts": [role_row(link) for link in account.contact_roles.select_related("contact").order_by("created_at", "id")],
            "deals": [deal_row(deal) for deal in account.deals.select_related("account", "owner")[:50]],
        })

    def patch(self, request, account_id):
        account = services.write_account(request.user, validated(AccountInput, request.data, partial=True), account_id)
        return Response(account_row(account))


class RoleView(SharedStudioView):
    def _target(self, request, deal_id=None, account_id=None):
        if deal_id:
            return {"deal": get_object_or_404(services.visible_deals(request.user), pk=deal_id)}
        return {"account": get_object_or_404(StudioAccount, pk=account_id)}

    def post(self, request, **target):
        link = services.link_contact(request.user, **self._target(request, **target), **validated(RoleInput, request.data))
        return Response(role_row(link), status=201)

    def delete(self, request, link_id, **target):
        services.unlink_contact(request.user, **self._target(request, **target), link_id=link_id)
        return Response(status=204)


class ContactsSearchView(SharedStudioView):
    def get(self, request):
        query = request.query_params.get("q", "").strip()[:254]
        if len(query) < 3:
            return Response({"results": []})
        contacts = Contact.objects.filter(Q(email__icontains=query) | Q(display_name__icontains=query)).order_by("email")
        return Response({"results": [contact_row(contact) for contact in contacts[:20]]})


class OwnersView(SharedStudioView):
    def get(self, request):
        return Response({"results": [staff_row(user) for user in sales_staff().order_by("first_name", "last_name", "pk")]})


class EmailInput(serializers.Serializer):
    contact_id = serializers.UUIDField()
    subject = serializers.CharField(max_length=200)
    body = serializers.CharField(max_length=10000)

    def validate_subject(self, value):
        if "\r" in value or "\n" in value:
            raise serializers.ValidationError("Enter a one-line subject.")
        return value


class EmailSendInput(EmailInput):
    confirmed_recipient = serializers.EmailField()
    confirmed_sender = serializers.EmailField()
    request_key = serializers.UUIDField()


class EmailPreviewView(StudioView):
    def post(self, request, deal_id):
        deal = get_object_or_404(services.visible_deals(request.user), pk=deal_id)
        return Response(email.preview(request.user, deal, **validated(EmailInput, request.data)))


class EmailSendView(StudioView):
    def post(self, request, deal_id):
        deal = get_object_or_404(services.visible_deals(request.user), pk=deal_id)
        result = email.queue(request.user, deal, **validated(EmailSendInput, request.data))
        return Response({"id": result.pk, "status": result.status}, status=202)
