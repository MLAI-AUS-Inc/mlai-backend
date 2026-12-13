"""Rules for issuing Pulse benefits. These never restrict saving or publishing."""
import hashlib
import re
import unicodedata

from django.db import connection
from django.db.models import Q

from founder_tools.models import VibeRaisingCompany
from roo.models import Ledger
from startup_updates.models import MonthlyUpdateApproval
from startup_updates.review_policy import NARRATIVE_MEMO_KEYS
from vibe_raising.registration import company_is_verified
from vibe_raising.validators import normalize_abn

# Count the author's words, not section labels, company boilerplate or metrics.
_FILLER = frozenset("test testing dummy placeholder lorem ipsum dolor sit amet asdf qwerty todo tbd none noted na".split())


def _narrative_text(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _narrative_text(item)
    elif isinstance(value, dict):
        yield from _narrative_text(value.get("text") or value.get("value"))
    elif isinstance(value, str):
        yield value


def substantive_update(memo):
    """Require a short narrative beyond blank fields, repeated words and placeholders."""
    if not isinstance(memo, dict):
        return False
    words = set()
    for field in NARRATIVE_MEMO_KEYS:
        for text in _narrative_text(memo.get(field)):
            text = unicodedata.normalize("NFKC", text).casefold()
            text = re.sub(r"https?://\S+|\{\{[^}]*\}\}", " ", text)
            for word in re.findall(r"[^\W_]+", text):
                if word not in _FILLER and any(c.isalpha() for c in word) and len(set(word)) > 1:
                    words.add(word)
    return len(words) >= 5 and sum(map(len, words)) >= 20


def reward_approval(draft, user):
    """Check the immutable publication, never the draft's editable working copy."""
    approval = MonthlyUpdateApproval.objects.select_related("revision").filter(
        revision_id=draft.published_revision_id, revision__draft_id=draft.pk, actor_id=user.pk,
    ).first()
    if not approval or approval.content_hash != approval.revision.content_hash:
        return None
    revision = approval.revision
    visibility = ["just_me" if revision.audience == "private" else revision.audience]
    if revision.audience not in ("private", "community", "public") or approval.audience_visibility != visibility:
        return None
    if not substantive_update(revision.structured_memo):
        return None
    return approval


def locked_business(company):
    """Recheck persisted verification and serialize claims across independent orgs.

    ABR verification resolves ACNs to the canonical ABN, including registrations
    entered using only an ACN. Associations without an ACN also have an ABN.
    Never take a row lock on a sibling organisation held by another publisher.
    """
    current = VibeRaisingCompany.objects.select_for_update().filter(
        pk=company.pk, organization_id=company.organization_id, closed_at__isnull=True,
    ).first()
    if not company_is_verified(current):
        return None, None
    abn = normalize_abn(current.abn)
    digest = hashlib.sha256(f"pulse:abn:{abn}".encode("ascii")).digest()
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [int.from_bytes(digest[:8], "big", signed=True)])
    return current, digest.hex()


def has_monthly_completion(draft, start, end, company, business):
    """Check paid business and org scopes, including receipts issued before this guard."""
    # Persisted fingerprints survive later changes to a company's ABN, URL or
    # organisation. Pre-guard receipts have no fingerprint, so resolve their
    # company and organisation prefixes from known registrations, even if closed.
    abn = normalize_abn(company.abn)
    pattern = r"^[\s-]*" + r"[\s-]*".join(abn) + r"[\s-]*$"
    registrations = VibeRaisingCompany.objects.filter(
        Q(organization_id=draft.organization_id) | Q(abn__regex=pattern),
    ).values_list("pk", "organization_id")
    keys = Q(idempotency_key__contains=f":business:{business}:")
    keys |= Q(idempotency_key__startswith=f"monthly_update_reward:organization:{draft.organization_id}:")
    legacy = Q()
    for company_id, org_id in registrations:
        legacy |= Q(idempotency_key__startswith=f"monthly_update_reward:{company_id}:")
        if org_id and org_id != draft.organization_id:
            legacy |= Q(idempotency_key__startswith=f"monthly_update_reward:organization:{org_id}:")
    if legacy:
        keys |= legacy & ~Q(idempotency_key__contains=":business:")
    calendar_month = Q(idempotency_key__endswith=f":month:{start:%Y-%m}") | (
        ~Q(idempotency_key__contains=":month:") & Q(created_at__gte=start, created_at__lt=end)
    )
    return Ledger.objects.filter(keys, calendar_month, source="STARTUP_UPDATE", kind="EARN").exists()
