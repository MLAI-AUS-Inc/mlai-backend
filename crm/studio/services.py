"""Studio account, deal, and intake operations shared by presentation layers."""
from calendar import monthrange
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from crm.email_aliases import canonical_emails
from crm.emails import normalize_contact_email
from crm.models import Contact

from .access import actor_allowed, assigned_only, can_assign, sales_staff
from .models import (
    ContactRole, DealStage, StudioAccount, StudioAccountContact, StudioActivity,
    StudioDeal, StudioDealContact, StudioIntake, StudioNote,
)

CLOSED = {DealStage.WON, DealStage.LOST}
ACTIVE = {DealStage.DISCOVERY, DealStage.SCOPING, DealStage.PROPOSAL}
TRANSITIONS = {
    DealStage.NEW: {DealStage.DISCOVERY, DealStage.LOST},
    DealStage.DISCOVERY: {DealStage.SCOPING, DealStage.LOST},
    DealStage.SCOPING: {DealStage.DISCOVERY, DealStage.PROPOSAL, DealStage.LOST},
    DealStage.PROPOSAL: {DealStage.SCOPING, DealStage.WON, DealStage.LOST},
    DealStage.WON: {DealStage.DISCOVERY},
    DealStage.LOST: {DealStage.DISCOVERY},
}
DEAL_FIELDS = {
    "title", "account_id", "owner_id", "next_action", "next_action_on", "expected_close_on",
    "budget_amount", "budget_currency", "proposal_amount", "proposal_currency",
    "pricing_basis", "delivery_project_url",
}


class SalesError(Exception):
    def __init__(self, code, status=400):
        super().__init__(code)
        self.code, self.status = code, status


def require_staff(actor):
    if not actor_allowed(actor):
        raise SalesError("studio_access_required", 403)


def require_shared_access(actor):
    require_staff(actor)
    if assigned_only(actor):
        raise SalesError("studio_manager_required", 403)


def visible_deals(actor):
    require_staff(actor)
    queryset = StudioDeal.objects.all()
    return queryset.filter(owner_id=actor.pk) if assigned_only(actor) else queryset


def may_read_deal(actor, deal):
    return actor_allowed(actor) and (not assigned_only(actor) or deal.owner_id == actor.pk)


def sales_today():
    return timezone.localdate(timezone=ZoneInfo("Australia/Sydney"))


def deal_queue(actor, filters):
    deals = visible_deals(actor).select_related("owner", "account")
    for field in ("stage", "source", "owner_id", "account_id"):
        if filters.get(field):
            deals = deals.filter(**{field: filters[field]})
    if q := filters.get("q"):
        deals = deals.filter(
            Q(title__icontains=q) | Q(account__name__icontains=q)
            | Q(contacts__email__icontains=q) | Q(contacts__display_name__icontains=q)
        ).distinct()
    if filters.get("unassigned"):
        deals = deals.filter(owner__isnull=True)
    today = sales_today()
    if filters.get("my_followups"):
        deals = deals.exclude(stage__in=CLOSED).filter(owner_id=actor.pk, next_action_on__lte=today)
    if filters.get("overdue"):
        deals = deals.exclude(stage__in=CLOSED).filter(next_action_on__lt=today)
    if filters.get("closing_this_month"):
        end = today.replace(day=monthrange(today.year, today.month)[1])
        deals = deals.exclude(stage__in=CLOSED).filter(expected_close_on__range=(today.replace(day=1), end))
    return deals


def _activity(deal, actor, kind, **changes):
    return StudioActivity.objects.create(
        deal=deal, actor=actor, kind=kind,
        changes={key: str(value) if value is not None else None for key, value in changes.items()},
    )


def _accept_replay(intake, actor, fingerprint):
    if intake.actor_id != actor.pk or intake.request_fingerprint != fingerprint:
        raise SalesError("request_key_conflict", 409)
    return intake.deal, False


def _account(account_id):
    try:
        return StudioAccount.objects.get(pk=account_id)
    except StudioAccount.DoesNotExist as exc:
        raise SalesError("account_not_found", 404) from exc


def create_deal(actor, values):
    require_shared_access(actor)
    values = values.copy()
    key = values.pop("request_key")
    email = normalize_contact_email(values.get("email"))
    if not email:
        raise SalesError("invalid_email")
    values["email"] = email
    fingerprint = sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()
    if intake := StudioIntake.objects.select_related("deal").filter(request_key=key).first():
        return _accept_replay(intake, actor, fingerprint)
    try:
        with transaction.atomic():
            account_id = values.get("account_id")
            account = _account(account_id) if account_id else None
            canonical_email = canonical_emails([email]).get(email, email)
            contact, _ = Contact.objects.get_or_create(
                email=canonical_email,
                defaults={"display_name": values.get("contact_name", ""), "source": Contact.Source.MANUAL},
            )
            deal = StudioDeal.objects.create(title=values["title"], account=account, source=values["source"])
            StudioDealContact.objects.create(deal=deal, contact=contact, role=ContactRole.ENQUIRER)
            if account:
                StudioAccountContact.objects.get_or_create(account=account, contact=contact, role=ContactRole.ENQUIRER)
            StudioIntake.objects.create(
                request_key=key, request_fingerprint=fingerprint, deal=deal, actor=actor,
                source=deal.source, source_reference=values.get("source_reference", ""), summary=values["summary"],
            )
            _activity(deal, actor, "created", stage=deal.stage)
            return deal, True
    except IntegrityError:
        if intake := StudioIntake.objects.select_related("deal").filter(request_key=key).first():
            return _accept_replay(intake, actor, fingerprint)
        raise


def _check_terms(deal):
    for amount, currency in ((deal.budget_amount, deal.budget_currency), (deal.proposal_amount, deal.proposal_currency)):
        if (amount is not None) != bool(currency):
            raise SalesError("amount_requires_currency")
    if (deal.proposal_amount is not None) != bool(deal.pricing_basis):
        raise SalesError("proposal_requires_pricing_basis")
    if deal.stage in ACTIVE and not (
        deal.owner_id and sales_staff().filter(pk=deal.owner_id).exists()
        and deal.next_action and deal.next_action_on
    ):
        raise SalesError("active_deal_requires_owner_and_followup")
    if deal.stage in {DealStage.PROPOSAL, DealStage.WON} and deal.proposal_amount is None:
        raise SalesError("proposal_required")
    if deal.delivery_project_url and deal.stage != DealStage.WON:
        raise SalesError("handover_requires_won_deal")


def lock_deal(actor, deal_id, revision=None):
    try:
        deal = visible_deals(actor).select_for_update().get(pk=deal_id)
    except StudioDeal.DoesNotExist as exc:
        raise SalesError("deal_not_found", 404) from exc
    if revision is not None and deal.revision != revision:
        raise SalesError("deal_changed", 409)
    return deal


@transaction.atomic
def edit_deal(actor, deal_id, revision, changes):
    deal = lock_deal(actor, deal_id, revision)
    changes = {key: value for key, value in changes.items() if key in DEAL_FIELDS and value != getattr(deal, key)}
    if "owner_id" in changes and not can_assign(actor):
        raise SalesError("studio_manager_required", 403)
    if "account_id" in changes and assigned_only(actor):
        raise SalesError("studio_manager_required", 403)
    if not changes:
        return deal
    if changes.get("owner_id") and not sales_staff().filter(pk=changes["owner_id"]).exists():
        raise SalesError("invalid_owner")
    if changes.get("account_id"):
        _account(changes["account_id"])
    for key, value in changes.items():
        setattr(deal, key, value)
    _check_terms(deal)
    deal.revision += 1
    deal.save()
    _activity(deal, actor, "updated", **changes)
    return deal


@transaction.atomic
def transition_deal(actor, deal_id, revision, stage, *, win_reference="", loss_reason=""):
    deal = lock_deal(actor, deal_id, revision)
    previous = deal.stage
    if stage not in TRANSITIONS[previous]:
        raise SalesError("invalid_stage_transition", 409)
    if stage == DealStage.WON and not win_reference:
        raise SalesError("win_reference_required")
    if stage == DealStage.LOST and not loss_reason:
        raise SalesError("loss_reason_required")
    deal.stage = stage
    deal.win_reference = win_reference if stage == DealStage.WON else ""
    deal.loss_reason = loss_reason if stage == DealStage.LOST else ""
    deal.closed_at = timezone.now() if stage in CLOSED else None
    if previous in CLOSED:
        deal.delivery_project_url = ""
    _check_terms(deal)
    deal.revision += 1
    deal.save()
    _activity(deal, actor, "stage_changed", previous=previous, stage=stage)
    return deal


@transaction.atomic
def add_note(actor, deal, body):
    deal = lock_deal(actor, deal.pk)
    return StudioNote.objects.create(deal=deal, author=actor, body=body)


@transaction.atomic
def write_account(actor, values, account_id=None):
    require_shared_access(actor)
    if account_id is None:
        return StudioAccount.objects.create(**values)
    try:
        account = StudioAccount.objects.select_for_update().get(pk=account_id)
    except StudioAccount.DoesNotExist as exc:
        raise SalesError("account_not_found", 404) from exc
    for key, value in values.items():
        setattr(account, key, value)
    account.save()
    return account


@transaction.atomic
def link_contact(actor, *, deal=None, account=None, contact_id, role):
    require_shared_access(actor)
    try:
        contact = Contact.objects.get(pk=contact_id)
    except Contact.DoesNotExist as exc:
        raise SalesError("contact_not_found", 404) from exc
    if deal is not None:
        deal = lock_deal(actor, deal.pk)
        link, created = StudioDealContact.objects.get_or_create(deal=deal, contact=contact, role=role)
        if created:
            _activity(deal, actor, "contact_linked", contact_id=contact_id, role=role)
    else:
        link, _ = StudioAccountContact.objects.get_or_create(account=account, contact=contact, role=role)
    return link


@transaction.atomic
def unlink_contact(actor, *, deal=None, account=None, link_id):
    require_shared_access(actor)
    if deal is not None:
        deal = lock_deal(actor, deal.pk)
        link = StudioDealContact.objects.filter(deal=deal, pk=link_id).first()
        if link:
            _activity(deal, actor, "contact_unlinked", contact_id=link.contact_id, role=link.role)
            link.delete()
    else:
        StudioAccountContact.objects.filter(account=account, pk=link_id).delete()
