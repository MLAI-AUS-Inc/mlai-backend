"""Durable one-to-one Studio email, independent of campaign and system mail."""
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.module_loading import import_string

from core.models import AccountBan
from crm.email_aliases import retained_email_aliases
from crm.emails import normalize_contact_email
from crm.models import Contact, EmailEvent
from crm.resend_feedback import next_delivery_state
from system_email import transport_resend

from .models import StudioDeal, StudioSalesEmail
from .services import SalesError, lock_deal, may_read_deal

RETRY_WINDOW = timedelta(hours=23)
MAX_ATTEMPTS = 8


def configuration():
    sender = normalize_contact_email(settings.STUDIO_SALES_FROM_EMAIL)
    reply_to = normalize_contact_email(settings.STUDIO_SALES_REPLY_TO)
    transport = getattr(settings, "STUDIO_SALES_EMAIL_TRANSPORT", "")
    if not (settings.STUDIO_SALES_SENDING_ENABLED and sender and reply_to
            and (transport or settings.STUDIO_SALES_RESEND_API_KEY)):
        raise SalesError("sales_email_unavailable", 503)
    return sender, reply_to


def _eligible(contact):
    addresses = {contact.email, *retained_email_aliases(contact.attributes)}
    return (
        contact.email_status == Contact.EmailStatus.ACTIVE
        and contact.marketing_consent != Contact.MarketingConsent.WITHDRAWN
        and not AccountBan.objects.annotate(email_key=Lower("email")).filter(
            Q(email_key__in=addresses) | Q(user_id=contact.user_id), revoked_at__isnull=True,
        ).exists()
    )


def _linked_contact(deal, contact_id):
    contact = deal.contacts.filter(pk=contact_id).first()
    if not contact:
        raise SalesError("recipient_not_linked", 404)
    if not _eligible(contact):
        raise SalesError("recipient_suppressed", 409)
    return contact


def preview(actor, deal, *, contact_id, subject, body):
    if not may_read_deal(actor, deal):
        raise SalesError("deal_not_found", 404)
    sender, reply_to = configuration()
    contact = _linked_contact(deal, contact_id)
    return {"sender": sender, "reply_to": reply_to, "recipient": contact.email, "subject": subject, "body": body}


@transaction.atomic
def queue(actor, deal, *, contact_id, subject, body, request_key, confirmed_recipient, confirmed_sender):
    deal = lock_deal(actor, deal.pk)
    if email := StudioSalesEmail.objects.filter(request_key=request_key).first():
        return _replay(email, actor, deal, contact_id, subject, body, confirmed_recipient, confirmed_sender)
    proposed = preview(actor, deal, contact_id=contact_id, subject=subject, body=body)
    if proposed["recipient"] != confirmed_recipient or proposed["sender"] != confirmed_sender:
        raise SalesError("email_preview_changed", 409)
    email, created = StudioSalesEmail.objects.get_or_create(request_key=request_key, defaults={
        "actor": actor, "deal": deal, "contact_id": contact_id, "next_attempt_at": timezone.now(), **proposed,
    })
    if not created:
        return _replay(email, actor, deal, contact_id, subject, body, confirmed_recipient, confirmed_sender)
    return email


def _replay(email, actor, deal, contact_id, subject, body, recipient, sender):
    if (email.actor_id, email.deal_id, email.contact_id, email.subject, email.body, email.recipient, email.sender) != (
        actor.pk, deal.pk, contact_id, subject, body, recipient, sender,
    ):
        raise SalesError("request_key_conflict", 409)
    return email


def _payload(email):
    return {
        "from": email.sender, "to": [email.recipient], "reply_to": email.reply_to,
        "subject": email.subject, "text": email.body,
        "tags": [{"name": "message", "value": "studio_sales"}],
    }


@transaction.atomic
def _dispatch_one(now):
    email = StudioSalesEmail.objects.select_for_update(skip_locked=True).filter(
        status="queued", next_attempt_at__lte=now,
    ).order_by("next_attempt_at", "id").first()
    if not email:
        return False
    try:
        sender, reply_to = configuration()
    except SalesError:
        return False  # Paused or disabled. Keep queued messages for review.
    deal = StudioDeal.objects.select_for_update().get(pk=email.deal_id)
    contact = email.contact
    email.attempts += 1
    if email.created_at + RETRY_WINDOW <= now:
        email.status, email.failure_code = "unknown", "provider_retry_window_expired"
    elif (not may_read_deal(email.actor, deal) or (email.sender, email.reply_to) != (sender, reply_to)
          or contact.email != email.recipient or not _eligible(contact)
          or not deal.contact_roles.filter(contact=contact).exists()):
        # A worker can lose its transaction after the provider accepted a send.
        # Even zero recorded attempts does not prove no earlier delivery.
        email.status, email.failure_code = "unknown", "eligibility_changed"
    else:
        key = f"studio-sales-{email.pk}"
        try:
            transport = getattr(settings, "STUDIO_SALES_EMAIL_TRANSPORT", "")
            if transport:
                email.provider_id = import_string(transport)(_payload(email), idempotency_key=key)
            else:
                email.provider_id = transport_resend.send_with_api_key(
                    _payload(email), idempotency_key=key, key=settings.STUDIO_SALES_RESEND_API_KEY,
                )
            email.status, email.failure_code = "sent", ""
        except transport_resend.SystemEmailRejected as exc:
            email.status, email.failure_code = "failed", exc.code
        except transport_resend.SystemEmailRetryable as exc:
            email.failure_code = exc.code
            if email.attempts >= MAX_ATTEMPTS:
                email.status = "unknown"
            else:
                email.next_attempt_at = now + timedelta(minutes=2 ** email.attempts)
    if email.status != "queued":
        email.next_attempt_at = None
    email.save(update_fields=["provider_id", "status", "attempts", "failure_code", "next_attempt_at", "updated_at"])
    return True


def dispatch_batch(limit=20):
    return sum(1 for _ in range(limit) if _dispatch_one(timezone.now()))


def timeline(deal):
    messages = list(deal.sales_emails.order_by("-created_at", "-id")[:100])
    by_provider = {message.provider_id: message for message in messages if message.provider_id}
    feedback = EmailEvent.objects.filter(provider_message_id__in=by_provider).order_by("occurred_at", "id")
    for event in feedback:
        message = by_provider[event.provider_message_id]
        if (message.sender, message.recipient) == (event.sender, event.recipient):
            message.status, message.failure_code = next_delivery_state(
                message.status, message.failure_code, event.event_type, bounce_type=event.bounce_type,
            )
    return [{"id": mail.pk, "recipient": mail.recipient, "subject": mail.subject, "status": mail.status,
             "failure_code": mail.failure_code, "created_at": mail.created_at} for mail in messages]
