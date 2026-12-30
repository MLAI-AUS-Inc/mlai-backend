"""Self-service publishing identities, isolated from the shared scheduler accounts."""

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .admin_access import AdminError, require_mlai_admin
from .socials import CalendarError, Destination, _configured_destinations, _identifier, _sign, _text
from .socials_models import PersonalSocialAccount, PersonalSocialProfile
from .socials_zernio import ZernioClient, ZernioError

logger = logging.getLogger(__name__)
NETWORKS = ("linkedin", "instagram", "twitter", "tiktok", "youtube")
_WELCOME = re.compile(r"https://zernio\.com/connect/welcome\?ticket=[A-Za-z0-9._~%+=/-]{1,8000}")


def _key(configured):
    key = settings.SOCIALS_PERSONAL_ZERNIO_KEY
    if not key or any(g.api_key == key for g in configured.values()):
        return None
    return key


def _grant(user, row, key):
    return Destination(
        id=row.account_id, platform=row.platform, label=row.username,
        profile=row.profile.provider_id, actor=row.platform_user_id, username=row.username,
        owner=str(user.community_chat_profile_id), organization_urn=None, can_publish=True,
        api_key=key, self_service=True,
    )


def _check_reserved(configured):
    # An operator must not accidentally turn a registered private identity into
    # a shared one by later adding it to the static configuration.
    if not configured:
        return
    matches = Q(provider_id__in={g.profile for g in configured.values()}) | Q(accounts__account_id__in=list(configured))
    for g in configured.values():
        if not g.organization_urn:
            matches |= Q(accounts__platform=g.platform, accounts__platform_user_id=g.actor)
    if PersonalSocialProfile.objects.filter(matches).exists():
        raise AdminError()


def personal_destinations(user, configured):
    """Resolve only completed identities of the current owner, never all provider accounts."""
    _check_reserved(configured)
    key = _key(configured)
    if not key:
        return {}
    rows = PersonalSocialAccount.objects.select_related("profile").filter(
        profile__user=user, verified_at__isnull=False, platform__in=NETWORKS,
    ).order_by("pk")
    return {row.account_id: _grant(user, row, key) for row in rows}


def choices(user, accounts, *, include_x, include_youtube):
    """Show the owner which personal networks can be added or finished."""
    if not settings.SOCIALS_PERSONAL_ZERNIO_KEY or not _key(_configured_destinations()):
        return []
    connected = {a["platform"] for a in accounts if a["owner"] == "personal"}
    pending = set(PersonalSocialAccount.objects.filter(
        profile__user=user, verified_at__isnull=True,
    ).values_list("platform", flat=True))
    return [{"platform": p, "status": "pending" if p in pending else "available"}
            for p in NETWORKS if p not in connected and (include_x or p != "twitter")
            and (include_youtube or p != "youtube")]


def _ensure_profile(user, client, configured):
    profile = PersonalSocialProfile.objects.filter(user=user).first()
    if profile is None:
        tag = "mlai-personal-" + _sign("personal-profile-v1", settings.COMMUNITY_CHAT_RELAY_URL,
                                      str(user.community_chat_profile_id))
        result = client.create_personal_profile(tag)
        provider_id = _identifier(result.get("id"))
        if result.get("externalId") != tag or any(g.profile == provider_id for g in configured.values()):
            raise CalendarError("connection_conflict")
        profile, _ = PersonalSocialProfile.objects.get_or_create(user=user, provider_id=provider_id)
    if any(g.profile == profile.provider_id for g in configured.values()):
        raise CalendarError("connection_conflict")
    return profile


def _check_connection(result, profile, platform):
    if result.get("profileId") != profile.provider_id or result.get("platform") != platform:
        raise CalendarError("connection_conflict")


def _start(user, platform, client, configured):
    profile = _ensure_profile(user, client, configured)
    if profile.accounts.filter(platform=platform).exists():
        raise CalendarError("connection_conflict")
    result = client.connect_personal(profile.provider_id, platform)
    _check_connection(result, profile, platform)
    url = result.get("authUrl")
    if (result.get("status") != "awaiting_authorization" or result.get("accountIds") != []
            or not isinstance(url, str) or not _WELCOME.fullmatch(url)):
        raise CalendarError("unavailable")
    require_mlai_admin(user)
    profile.accounts.create(platform=platform, connection_id=_identifier(result.get("id")))
    return {"auth_url": url}


def _finish(user, platform, client, configured, key):
    row = PersonalSocialAccount.objects.select_related("profile").filter(
        profile__user=user, platform=platform,
    ).first()
    if row is None:
        raise CalendarError("connection_conflict")
    if row.verified_at:
        return {"status": "connected"}
    pending = PersonalSocialAccount.objects.filter(pk=row.pk, profile__user=user, verified_at__isnull=True)
    try:
        result = client.get_connection(row.connection_id)
    except ZernioError as exc:
        # A login can remain valid for three hours. A missing connection alone
        # is not proof that the account was never added or billed.
        if (exc.code != "not_found" or timezone.now() < row.created_at + timedelta(hours=3)
                or client.has_account(row.profile.provider_id, platform)):
            raise
        pending.delete()
        return {"status": "expired"}
    _check_connection(result, row.profile, platform)
    status = result.get("status")
    if status in ("awaiting_authorization", "awaiting_selection"):
        return {"status": "pending"}
    if status in ("expired", "failed") and result.get("accountIds") == []:
        pending.delete()
        return {"status": "expired"}
    ids = result.get("accountIds")
    if status != "connected" or not isinstance(ids, list) or len(ids) != 1:
        raise CalendarError("connection_conflict")
    row.account_id = _identifier(ids[0])
    if row.account_id in configured:
        raise CalendarError("connection_conflict")
    account = client.get_account(row.account_id)
    row.platform_user_id = _text(account.get("platformUserId"), 255)
    row.username = _text(account.get("username"), 255)
    for grant in configured.values():
        if grant.platform != platform or grant.organization_urn:
            continue
        # TikTok app-scoped identifiers can differ between OAuth applications.
        same_handle = (platform == "tiktok" and grant.username.lstrip("@").casefold()
                       == row.username.lstrip("@").casefold())
        if grant.actor == row.platform_user_id or same_handle:
            raise CalendarError("connection_conflict")
    _grant(user, row, key).check_identity(client, account)
    health = client.account_health(row.account_id)
    areas = health.get("scopeAreas")
    if (health.get("profileId") != row.profile.provider_id or health.get("platform") != platform
            or health.get("canPost") is not True or health.get("needsReconnect") is not False
            or (areas is not None and (not isinstance(areas, dict) or areas.get("posting") != "granted"))):
        raise CalendarError("unavailable")
    # Only the login opened for this user can complete. Unique constraints
    # arbitrate concurrent claims, including aliases in another private profile.
    with transaction.atomic():
        require_mlai_admin(user)
        if not pending.update(account_id=row.account_id, platform_user_id=row.platform_user_id,
                              username=row.username, verified_at=timezone.now()):
            raise CalendarError("connection_conflict")
    return {"status": "connected"}


def connect(user, data, *, finish=False):
    """Start or verify a hosted login using only the signed-in user's server-owned profile."""
    require_mlai_admin(user)
    configured = _configured_destinations()
    key = _key(configured)
    if not key:
        raise AdminError()
    allowed = {"platform"} if finish else {"platform", "confirm_cost"}
    if (not isinstance(data, dict) or data.keys() != allowed or data["platform"] not in NETWORKS
            or (not finish and data["confirm_cost"] is not True)):
        raise CalendarError()
    platform = data["platform"]
    if any(g.owner == str(user.community_chat_profile_id) and g.platform == platform
           for g in configured.values()):
        raise CalendarError("connection_conflict")
    _check_reserved(configured)
    outcome = "unavailable"
    try:
        client = ZernioClient(key)
        if finish:
            answer = _finish(user, platform, client, configured, key)
            outcome = answer["status"]
            return answer
        # Prevent simultaneous starts without holding a database lock over HTTP.
        if not cache.add("socials:connect:" + _sign(str(user.pk), platform), True, timeout=60):
            raise CalendarError("rate_limited")
        answer = _start(user, platform, client, configured)
        outcome = "started"
        return answer
    except (AdminError, CalendarError) as exc:
        outcome = exc.code
        raise
    except IntegrityError:
        outcome = "connection_conflict"
        raise CalendarError(outcome) from None
    except ZernioError as exc:
        outcome = exc.code
        raise CalendarError({"conflict": "connection_conflict", "rate_limited": "rate_limited"}
                            .get(exc.code, "unavailable")) from None
    finally:
        logger.info("socials.connection actor=%s network=%s outcome=%s", user.pk, platform, outcome)
