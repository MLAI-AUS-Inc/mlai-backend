"""Admission for one reviewed private draft or one manual topic batch.

The outbox row is the command receipt. Its private envelope identifies the
requester and accepted terms. Only the server-built request goes to the worker.
The organization lock serializes the intent across browsers and devices.
"""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from founder_tools.services import founder_actor_id_for_user
from integrations.services import article_generation as generation
from workflow_runs.models import ContentFactoryRun

from . import billing, first_article_entitlement as grants, service_capabilities
from .article_briefs import BriefError
from .article_briefs_store import locked_briefs, open_briefs
from .company_billing import billing_user_for_organization
from .contract import REVIEWED_REQUEST_SOURCE
from .dispatch_models import ContentFactoryDispatchOutbox as Outbox
from .reviewed_inputs import _article_fields, _profile, brief_defaults, digest, resolve_inputs
from .website_contract import WebsiteAuthorityError

ORDER = "reviewed_order_v1"
QUOTE_SECONDS = 600
SALT = "content-factory.reviewed-order.v1"


def _changed():
    return BriefError(409, "quote_changed", "The order details or payment changed. Review the current price.")


def _conflict():
    return BriefError(409, "operation_conflict", "Check your original order before trying again.")


def _denied():
    return BriefError(403, "order_not_allowed", "Ask a founder to review your startup access.")


def _writable(operation):
    if not (service_capabilities.reviewed_start_enabled(operation)
            and getattr(settings, "MY_STARTUP_ARTICLE_BRIEFS_ENABLED", False) and service_capabilities.writable()):
        raise BriefError(503, "orders_unavailable", "New orders are unavailable. Saved work is still available.")


def _request_key(context, user, key):
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key):
        raise BriefError(400, "invalid_key", "Use a valid order identifier.")
    # Preserve room within the 100-character run, job and ledger identifiers.
    return "reviewed:" + digest([str(context.organization.pk), str(context.company.pk), user.pk, key])


def _owned(row, context, user):
    meta = (row.payload or {}).get(ORDER, {})
    request = row.payload.get("request", {})
    if (not isinstance(meta, dict) or meta.get("user_id") != user.pk or row.organization_id != context.organization.pk
            or meta.get("company_id") != str(context.company.pk)
            or request.get("roo_points_requested_by_user_id") != user.pk
            or row.client_request_id != request.get("client_request_id")
            or row.client_request_id != _request_key(context, user, meta.get("client_request_id"))):
        raise _conflict()
    return meta


def _receipt(session, user, key, *, body_hash=None):
    context = session._context
    row = Outbox.objects.filter(organization=context.organization,
                                client_request_id=_request_key(context, user, key)).first()
    if row is None:
        return None
    meta = _owned(row, context, user)
    if meta["product"] == "research" and context.role != "owner":
        raise _denied()
    if body_hash is not None and meta.get("body_hash") != body_hash:
        raise _conflict()
    return row


def lookup(context, user, client_request_id):
    """Read an authorised order even after a flag rollback, edit or brief discard."""
    with open_briefs(context, user) as session:
        return _receipt(session, user, client_request_id)


def defaults(context, user):
    """Current values suitable for a new private brief. Does not create one."""
    with open_briefs(context, user) as session:
        return brief_defaults(session)


def require_site_for_writing(config, *, first):
    """Apply the first-only and all-article gates independently. Research never calls this."""
    from .content_first_article import every_article_needs_a_website, requires_connected_website
    if not (every_article_needs_a_website() or first and requires_connected_website()):
        return
    import website_adapter
    from .website_models import WebsiteConnection
    try:
        connection = config.website_connection if config else None
        if (connection is not None and connection.organization_id == config.organization_id
                and connection.state in {WebsiteConnection.State.CONNECTED, WebsiteConnection.State.PAUSED}
                and website_adapter.before_writing(config) is None):
            if website_adapter.on_new_path(connection):
                state = website_adapter.state_of(connection)["state"]
                if state in {"ready", "getting_ready", "we_are_on_it", "needs_you"}:
                    return
            elif every_article_needs_a_website():
                return
    except Exception:
        # The presentation helper treats an unreadable adapter as an optional
        # missing preview. It cannot give permission for a paid order.
        raise BriefError(503, "site_unknown", "We couldn't confirm your website. Check again before ordering.") from None
    raise BriefError(409, "website_not_connected", "Connect an eligible website before requesting an article.")


def _first_article(org):
    from founder_articles.models import Article
    from .models import WrittenArticle
    from .run_state import ARTICLE_WORKFLOWS
    return not (Article.objects.filter(organization=org).exists() or WrittenArticle.objects.filter(organization=org).exists()
                or ContentFactoryRun.objects.filter(organization=org, workflow__in=ARTICLE_WORKFLOWS,
                                                     status="completed").exists())


def _payer(session, user, cost):
    context = session._context
    if context.role != "owner":
        # A legacy invitation permits personal brief editing without permitting
        # a spend. Reuse the paid command's explicit billing and founder checks.
        from .paid_article_commands import _current_user, PaidArticleCommandRefusal
        from founder_tools.startup_team import _roster
        try:
            _current_user(context, user, session._config, _roster(session._config),
                          confirmed_points=cost, cost_confirmed=True)
        except PaidArticleCommandRefusal:
            raise _denied() from None
    try:
        return billing_user_for_organization(context.organization, user)
    except WebsiteAuthorityError:
        raise BriefError(409, "company_billing_founder_unavailable", "Ask a founder to check company billing.") from None


def _balance(payer):
    """Read available whole points without creating an empty wallet or ignoring holds."""
    from roo.digital_points import available_balance
    from roo.models import PointsAccount
    from roo.services import PointsService
    account = PointsAccount.objects.filter(user=payer).first()
    if account is None:
        return 0
    PointsService._ensure_microroo_account(account)
    return available_balance(payer, account) // 1_000_000


def _price(session, user, product, fields):
    context = session._context
    org = context.organization
    grant = False
    if product == "article":
        grant = context.role == "owner" and grants.quote_is_free(organization=org, user=user,
                                                                  data=fields, config=session._config)
        price = 0 if grant else billing.get_content_factory_article_cost_points(org.domain, user=user)
        payer = user if grant else _payer(session, user, price)
    else:
        count = fields["requested_topic_count"]
        grant = count <= grants.FREE_TOPIC_BATCH_MAX and grants.topic_batch_free(org, user)
        price = 0 if grant else billing.get_content_factory_research_cost_points(org.domain, count)
        payer = user
    minimum = price
    if product == "research" and price and billing.research_needs_minimum_balance(fields):
        minimum += billing.get_content_factory_ai_agent_required_points(org.domain)
    source = "free" if not price else "company" if product == "article" and org.billing_user_id == payer.pk else "personal"
    label = {"free": "Free", "company": "Company points", "personal": "Your points"}[source]
    available = _balance(payer) if price else None
    reason = None
    if price and available < minimum:
        if user.pk != payer.pk:
            reason = "Ask a founder to check the company balance."
        else:
            gap = minimum - available
            reason = f"You need {gap} more point{'s' if gap != 1 else ''} to start."
    return payer, grant, {"price": price, "free": price == 0, "payer": source, "payerLabel": label,
                          "minimumBalance": minimum, "available": available if user.pk == payer.pk else None,
                          "reason": reason, "allowed": reason is None}


def _intent(context, user, brief_id, revision, product, scope):
    base = digest([str(context.company.pk), user.pk, str(brief_id), revision, product, scope])
    previous = Outbox.objects.filter(organization=context.organization,
                                     payload__reviewed_order_v1__intent_base=base).order_by("-pk").first()
    if previous is not None and previous.state != "failed":
        from .research_delivery import DELIVERY_KEY
        from .research_history import DELIVERED
        from .reviewed_settlement import SETTLEMENT, PENDING, FAILED
        run = ContentFactoryRun.objects.filter(organization=context.organization, run_id=previous.run_id,
                                              run_request__client_request_id=previous.client_request_id).first()
        finished = False
        if run and previous.state == "delivered" and not (run.run_request or {}).get("dispatch_pending_resolution"):
            result = run.result or {}
            if product == "research":
                settled = (result.get(SETTLEMENT) or {}).get("state")
                frozen = (result.get(DELIVERY_KEY) or {}).get("delivery", {}).get("classificationFrozen")
                finished = (settled and settled not in (*PENDING, "pending")
                            and (run.status in FAILED or run.status in DELIVERED and frozen is True))
            else:
                from founder_articles.unwritten import closed
                finished = ((run.status == "cancelled" or closed(run)) and not run.resume_available
                            and not result.get("reconciliation_refund_pending"))
        if not finished:
            raise BriefError(409, "order_in_progress", "Open the existing order to check its progress.")
    # A deliberate fresh review after a definitive result starts a new intent.
    # A stale second-device quote from before that result cannot accept it.
    return base, digest([base, previous.pk if previous else None])


@dataclass
class Admission:
    public: dict
    fields: dict
    payer: object
    grant: bool
    first: bool
    versions: dict
    base: str
    intent: str
    binding: str
    anyway: bool = False


def _review(session, user, brief_id, revision, product, scope, *, anyway=False):
    _writable(product)
    context = session._context
    org = context.organization
    fields, versions = resolve_inputs(session, brief_id, revision, product, scope, anyway=anyway)
    base, intent = _intent(context, user, brief_id, revision, product, scope)
    first = product == "article" and _first_article(org)
    if product == "article":
        require_site_for_writing(session._config, first=first)
    payer, grant, price = _price(session, user, product, fields)
    public = {"briefId": str(brief_id), "revision": revision, "product": product, "scope": scope, **price}
    # Never embed content, payer identity or balance in the signed token.
    binding = digest([user.pk, str(org.pk), str(context.company.pk), context.role, org.domain,
                      intent, fields, versions, payer.pk, grant, first,
                      {key: value for key, value in public.items() if key != "available"},
                      *(["write_anyway"] if anyway else [])])
    return Admission(public, fields, payer, grant, first, versions, base, intent, binding, anyway)


def _now():
    return int(timezone.now().timestamp())


def _expires(stamp):
    return datetime.fromtimestamp(stamp, dt_timezone.utc).isoformat()


def quote(context, user, brief_id, expected_revision, product, scope, *, anyway=False):
    """Price the exact saved action. Neither opening a review nor checking a balance orders work.

    ``anyway`` is the founder's own choice to write about a topic that an article of theirs covers. The quote binds it.
    """
    with locked_briefs(context, user, write=True) as session:
        review = _review(session, user, brief_id, expected_revision, product, scope, anyway=anyway)
        expiry = _now() + QUOTE_SECONDS
        key = _token(expiry, review.binding)
        return {**review.public, "expiresAt": _expires(expiry), "quoteId": key}


def _token(expiry, binding):
    # Only the expiry and keyed signature leave the server. An unkeyed hash of
    # the private terms could reveal a payer identity by comparison.
    signature = signing.Signer(salt=SALT).signature(f"{expiry}.{binding}")
    return f"{expiry}.{signature}"


def _verify(review, quote_id):
    if not isinstance(quote_id, str) or len(quote_id) > 255 or not quote_id.isascii():
        raise _changed()
    try:
        expiry = int(quote_id.split(".", 1)[0])
    except ValueError:
        raise _changed() from None
    if not constant_time_compare(_token(expiry, review.binding), quote_id):
        raise _changed()
    if expiry <= _now():
        raise BriefError(409, "quote_expired", "Review the current price before ordering.")
    if not review.public["allowed"]:
        raise BriefError(402, "balance_required", review.public["reason"])
    review.public["expiresAt"] = _expires(expiry)


def _charge(session, user, review, payload):
    """Grant or charge exactly the reviewed amount. Never fall through from a lost grant."""
    from roo.permissions import IdempotencyConflictError
    org, product = session._context.organization, review.public["product"]
    key, actor = payload["client_request_id"], payload["slack_user_id"]
    price = review.public["price"]
    data = {**payload, "expected_cost_points": price}
    article = product == "article"
    action = billing.CONTENT_FACTORY_ACTION_ARTICLE_GENERATION if article else (
        "topic_discovery" if review.grant and billing.research_needs_minimum_balance(payload)
        else billing.CONTENT_FACTORY_ACTION_CONTENT_ISLAND_TOPIC_GENERATION)
    if review.grant:
        if article:
            grant = grants.reserve_entitlement(organization=org, user=user, client_request_id=key,
                                               data=data, config=session._config)
        else:
            grant = grants.grant_topic_batch(organization=org, user=user, client_request_id=key,
                                             requested_topic_count=payload["requested_topic_count"])
        if grant is None or grant.user_id != user.pk or grant.reference_id != grants._reference(key):
            raise _changed()
        stamp = grants.entitled_authorization(domain=org.domain, action=action, ledger=grant)
    else:
        try:
            args = dict(user=user, actor_id=actor, article_request=data, resolved_domain=org.domain)
            if article:
                charged, ledger, amount = generation.charge_content_factory_request_for_user(
                    **args, prevalidated_admission=True)
            else:
                charged, ledger, amount = generation.charge_content_factory_topic_generation_for_user(**args)
        except generation.InsufficientRooPointsError:
            raise BriefError(402, "balance_required", "Check the available points before confirming.") from None
        except (generation.ArticleGenerationError, IdempotencyConflictError, WebsiteAuthorityError):
            raise _changed() from None
        if amount != price or charged.pk != review.payer.pk or price and (
                not ledger or ledger.user_id != charged.pk or ledger.delta_microroo != -price * 1_000_000):
            raise _changed()
        stamp = billing.build_roo_points_authorization_payload(
            domain=org.domain, action=action, cost_points=price, required_points=review.public["minimumBalance"],
            billing_status="charged" if price else "free", ledger_id=getattr(ledger, "pk", None),
            current_balance=_balance(charged) if charged.pk == user.pk else None)
    payload.update(stamp, roo_points_requested_by_user_id=user.pk, roo_points_billing_user_id=review.payer.pk)


def _reserve(session, user, review, key, body_hash, *, original_key=None):
    from .dispatch_binding import reserve_portable_dispatch_intent
    from .dispatch_outbox import process_dispatch_outbox, reserve_dispatch
    from roo.models import Ledger
    context = session._context
    org = context.organization
    worker_key = _request_key(context, user, key)
    product = review.public["product"]
    article = product == "article"
    endpoint, workflow = ("article", "article_generation") if article else ("discovery", "auto_discovery")
    actor = founder_actor_id_for_user(user)
    if original_key is None and Outbox.objects.filter(
        organization=org, payload__reviewed_order_v1__company_id=str(context.company.pk),
        payload__reviewed_order_v1__user_id=user.pk, payload__reviewed_control_v1__client_request_id=key,
    ).exists():
        raise _conflict()
    if (Outbox.objects.filter(client_request_id=worker_key).exists()
            or ContentFactoryRun.objects.filter(run_request__client_request_id=worker_key).exists()
            or Ledger.objects.filter(reference_type__in=["CONTENT_FACTORY", grants.REFERENCE_TYPE],
                                     reference_id=grants._reference(worker_key)).exists()):
        raise _conflict()
    payload = {**review.fields, "domain": org.domain, "slack_user_id": actor,
               "client_request_id": worker_key, "request_source": REVIEWED_REQUEST_SOURCE,
               "dispatch_outbox_reserved": True}
    _charge(session, user, review, payload)
    row = reserve_dispatch(organization=org, payload=payload, endpoint=endpoint, workflow=workflow,
                           billing_user_id=review.payer.pk, actor_id=actor)
    if ORDER in row.payload or row.payload.get("request") != payload:
        raise _conflict()
    metadata = {
        "user_id": user.pk, "company_id": str(context.company.pk), "client_request_id": key,
        "brief_id": review.public["briefId"], "revision": review.public["revision"], "product": product,
        "scope": review.public["scope"], "versions": review.versions, "first": review.first,
        "quote": {k: v for k, v in review.public.items() if k != "available"},
        "body_hash": body_hash, "intent_base": review.base, "intent": review.intent,
        "accepted_at": timezone.now().isoformat(), "original_request_id": original_key,
        "request_hash": digest(payload), **({"write_anyway": True} if review.anyway else {}),
    }
    row.payload = {**row.payload, ORDER: metadata}
    row.save(update_fields=["payload", "updated_at"])
    if article:
        reserve_portable_dispatch_intent(organization=org, workflow=workflow, actor_id=actor, payload=payload)
    else:
        from integrations.services.daily_research_policy import record_engagement
        ContentFactoryRun.objects.create(run_id=worker_key, workflow=workflow, organization=org, domain=org.domain,
                                         status="queued", current_step="queued", slack_user_id=actor,
                                         run_request={**payload, "dispatch_pending_resolution": True})
        record_engagement(org, resume=False)
    transaction.on_commit(lambda: process_dispatch_outbox(only_id=row.pk), robust=True)
    return row


def _preflight(context, user, review):
    # Activation belongs outside the debit transaction. The legacy member path
    # is independently checked by the paid HTTP command under the startup lock.
    if review.public["product"] == "article" and context.role == "owner":
        try:
            generation.require_article_activation(domain=context.organization.domain,
                actor_id=founder_actor_id_for_user(user), user=user, article_request=review.fields)
        except (WebsiteAuthorityError, generation.ArticleGenerationError):
            raise _denied() from None


def _lock_accounts(session, user):
    org = session._context.organization
    accounts = {u.pk: u for u in get_user_model().objects.select_for_update().filter(
        pk__in=[user.pk, org.billing_user_id], is_active=True).order_by("pk")}
    if user.pk not in accounts:
        raise _denied()
    return accounts[user.pk]


def place(context, user, brief_id, expected_revision, product, scope, quote_id, client_request_id, *, anyway=False):
    """Recover the original command first, then recheck consent atomically with its debit and outbox."""
    body_hash = digest([str(brief_id), expected_revision, product, scope, quote_id])
    with locked_briefs(context, user) as session:
        prior = _receipt(session, user, client_request_id, body_hash=body_hash)
        if prior is not None:
            return prior
    with locked_briefs(context, user, write=True) as session:
        prior = _receipt(session, user, client_request_id, body_hash=body_hash)
        if prior is not None:
            return prior
        review = _review(session, user, brief_id, expected_revision, product, scope, anyway=anyway)
        _verify(review, quote_id)
        authorized = session._context
    _preflight(authorized, user, review)
    with locked_briefs(context, user, write=True) as session:
        prior = _receipt(session, user, client_request_id, body_hash=body_hash)
        if prior is not None:
            return prior
        fresh = _lock_accounts(session, user)
        review = _review(session, fresh, brief_id, expected_revision, product, scope, anyway=anyway)
        _verify(review, quote_id)
        row = _reserve(session, fresh, review, client_request_id, body_hash)
    row.refresh_from_db()
    return row


def _confirmed_article(session, meta, request):
    """Recheck live rights and approved references without reading later private edits."""
    from .article_briefs import _check_reader
    review = meta["versions"]["article"]
    _check_reader(session, review, reviewing=True)
    require_site_for_writing(session._config, first=meta["first"])
    if review["reader"]["mode"] == "approved":
        from .editorial_catalog import article_brief_for_catalog
        try:
            if article_brief_for_catalog(session.strategy, request) != request.get("editorial_brief"):
                raise _changed()
        except ValueError:
            raise _changed() from None
    elif not (session.can_use_one_off and request["reviewed_instructions"].get("article_only_reader")):
        raise _denied()


def _replacement(session, user, row, title):
    from .article_briefs import _words
    from .content_first_article import normalise_title
    from .article_publication_evidence import useful_delivery
    _writable("switch")
    meta, request = _owned(row, session._context, user), row.payload["request"]
    if (session._context.role != "owner" or meta["product"] != "article" or meta.get("original_request_id")
            or not grants.original_entitled_request(request) or meta.get("request_hash") != digest(request)
            or not row.run_id or row.state != "delivered"):
        raise _denied()
    if not isinstance(title, str) or "\x00" in title or _words(title, "reviewTitle", 160) != title:
        raise BriefError(400, "replacement_title", "Check the replacement title.")
    if not normalise_title(title) or normalise_title(title) == normalise_title(request["topic"]):
        raise BriefError(409, "replacement_title", "Choose a different title for this draft.")
    run = ContentFactoryRun.objects.select_for_update().filter(
        organization=session._context.organization, run_id=row.run_id, run_request__client_request_id=row.client_request_id,
    ).first()
    if not run or useful_delivery(run) or hasattr(run, "founder_article"):
        raise _conflict()
    _confirmed_article(session, meta, request)
    profile = _profile(session)
    if any(profile[key] != meta["versions"][key] for key in ("acceptedProfileRevision", "siteRevision")):
        raise _changed()
    versions = deepcopy(meta["versions"])
    versions["article"]["selection"] = None
    instructions = request["reviewed_instructions"]
    review = {**versions["article"], "reviewTitle": title, "writerNotes": instructions["notes"],
              "outline": instructions["outline"]}
    fields = _article_fields(session, review, profile)
    return run, fields, versions


def preflight_replacement(context, user, original_row, title):
    """Prove the named free replacement is still admissible before asking to stop the original."""
    with locked_briefs(context, user, write=True) as session:
        run, _, _ = _replacement(session, user, original_row, title)
        if not grants.next_attempt_admissible(context.organization, user, run, config=session._config):
            raise _changed()


def restart_free_article(context, user, original_row, title, client_request_id):
    """Start only the approved replacement, after E has durably confirmed the original stop."""
    body_hash = digest(["switch", original_row.client_request_id, title])
    with locked_briefs(context, user, write=True) as session:
        row = Outbox.objects.select_for_update().get(pk=original_row.pk, organization=context.organization)
        meta = _owned(row, session._context, user)
        command = row.payload.get("reviewed_control_v1", {})
        if (command.get("action") != "switch" or command.get("run_id") != row.run_id
                or command.get("title") != title or command.get("client_request_id") != client_request_id
                or command.get("state") not in {"stopped", "replaced"}):
            raise _conflict()
        prior = _receipt(session, user, client_request_id, body_hash=body_hash)
        if prior is not None:
            return prior
        fresh = _lock_accounts(session, user)
        run, fields, versions = _replacement(session, fresh, row, title)
        if run.status != "cancelled" or command["state"] != "stopped":
            raise _conflict()
        payer, grant, price = _price(session, fresh, "article", fields)
        if not grant or price["price"] != 0:
            raise _changed()
        public = {**meta["quote"], **price, "expiresAt": _expires(_now())}
        review = Admission(public, fields, payer, True, meta["first"], versions, meta["intent_base"],
                           digest(["switch", row.client_request_id]), "")
        child = _reserve(session, fresh, review, client_request_id, body_hash, original_key=row.client_request_id)
    child.refresh_from_db()
    return child
