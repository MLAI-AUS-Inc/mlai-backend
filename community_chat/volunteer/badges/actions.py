"""Signed Approve and Skip buttons for badge proposals in the daily report (02 §8.5 v2, B13).

The backend signs each button value per recipient when it sends the report;
Roo checks it, then calls the internal decision route, which checks it again
and re-checks everything else (account, role, not the member or nominator).
A valid token on its own never grants anything.

Token format (shared with Roo's ``roo/badge_actions.py``; keep the two in step):

    <base64url(payload JSON)>.<base64url(HMAC-SHA256(key, encoded payload))>

    key     = HMAC-SHA256(BADGE_ACTION_SIGNING_SECRET, b"mlai-badge-proposal-action-v1")
    payload = {"d": "approve"|"skip", "exp": int, "iat": int,
               "pid": "<proposal uuid>", "u": "<recipient Slack user id>", "v": 1}

JSON is serialised with sorted keys and no spaces; padding is stripped.
Tokens live at most 72 hours.

Off unless ``COMMUNITY_CHAT_BADGES_SLACK_DECISIONS_ENABLED`` is on and the
secret has at least 32 characters; the report then keeps its v1 Review links only.
"""

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from uuid import UUID

from django.conf import settings

from .recipients import SLACK_USER_ID

APPROVE_ACTION = "badge_proposal_approve"
SKIP_ACTION = "badge_proposal_skip"
DECISIONS = ("approve", "skip")
MAX_TTL_SECONDS = 72 * 60 * 60
MIN_SECRET_LENGTH = 32
MAX_TOKEN_LENGTH = 2000
_CONTEXT = b"mlai-badge-proposal-action-v1"


class BadgeActionTokenError(ValueError):
    """The button value cannot be trusted. ``code`` is ``invalid_token`` or ``expired_token``."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BadgeAction:
    proposal_id: str
    decision: str
    recipient_slack_id: str
    issued_at: int
    expires_at: int


def _secret():
    return str(getattr(settings, "BADGE_ACTION_SIGNING_SECRET", "") or "").strip()


def enabled():
    """Whether signed buttons are on (the switch plus a long enough shared secret)."""
    return bool(getattr(settings, "COMMUNITY_CHAT_BADGES_SLACK_DECISIONS_ENABLED", False)) and (
        len(_secret()) >= MIN_SECRET_LENGTH)


def _encode(value):
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode(value):
    try:
        return base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (ValueError, TypeError) as exc:
        raise BadgeActionTokenError("invalid_token") from exc


def _signature(encoded):
    secret = _secret()
    if len(secret) < MIN_SECRET_LENGTH:
        raise BadgeActionTokenError("invalid_token")
    key = hmac.new(secret.encode("utf-8"), _CONTEXT, hashlib.sha256).digest()
    return hmac.new(key, encoded.encode("ascii"), hashlib.sha256).digest()


def issue_token(proposal_id, decision, recipient_slack_id, *, now=None, ttl_seconds=MAX_TTL_SECONDS):
    """Sign one button value for ``recipient_slack_id``."""
    if decision not in DECISIONS or not SLACK_USER_ID.fullmatch(str(recipient_slack_id or "")):
        raise BadgeActionTokenError("invalid_token")
    if not 1 <= int(ttl_seconds) <= MAX_TTL_SECONDS:
        raise BadgeActionTokenError("invalid_token")
    issued = int(time.time() if now is None else now)
    payload = {"d": decision, "exp": issued + int(ttl_seconds), "iat": issued,
               "pid": str(UUID(str(proposal_id))), "u": str(recipient_slack_id), "v": 1}
    encoded = _encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    return f"{encoded}.{_encode(_signature(encoded))}"


def verify_token(token, *, now=None):
    """Decode a button value, trusting none of its fields until the signature and expiry check out."""
    raw = str(token or "")
    if len(raw) > MAX_TOKEN_LENGTH or raw.count(".") != 1:
        raise BadgeActionTokenError("invalid_token")
    encoded, signature = raw.split(".", 1)
    if not encoded or not signature or not encoded.isascii():
        raise BadgeActionTokenError("invalid_token")
    if not hmac.compare_digest(_decode(signature), _signature(encoded)):
        raise BadgeActionTokenError("invalid_token")
    try:
        payload = json.loads(_decode(encoded).decode("utf-8"))
        action = BadgeAction(str(UUID(str(payload["pid"]))), str(payload["d"]), str(payload["u"]),
                             int(payload["iat"]), int(payload["exp"]))
        version = int(payload["v"])
    except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
        raise BadgeActionTokenError("invalid_token") from exc
    if version != 1 or action.decision not in DECISIONS or not SLACK_USER_ID.fullmatch(action.recipient_slack_id):
        raise BadgeActionTokenError("invalid_token")
    if not 1 <= action.expires_at - action.issued_at <= MAX_TTL_SECONDS:
        raise BadgeActionTokenError("invalid_token")
    current = int(time.time() if now is None else now)
    if action.issued_at > current + 30:
        raise BadgeActionTokenError("invalid_token")
    if current >= action.expires_at:
        raise BadgeActionTokenError("expired_token")
    return action


def signer_for(recipient_slack_id):
    """``sign(proposal_id, decision) -> token`` for one report recipient, or None while signed buttons are off."""
    if not enabled() or not SLACK_USER_ID.fullmatch(str(recipient_slack_id or "")):
        return None
    now = int(time.time())
    return lambda proposal_id, decision: issue_token(proposal_id, decision, recipient_slack_id, now=now)


def decide_from_slack(proposal_id, *, slack_user_id, decision, token):
    """The internal decision route's checks, in order. Returns ``{"outcome": ...}``.

    Raises ``BadgeAdminError`` with Roo's refusal codes: ``badges_disabled``,
    ``invalid_token``/``expired_token`` (the token must name this proposal,
    this decision and this clicker), ``account_not_found``, ``not_permitted``,
    then ``admin_badges.decide``'s own (``self_approval_forbidden``,
    ``nominator_cannot_approve``, ``not_found``, ``already_decided``,
    ``ineligible``).
    """
    from community_chat.admin_badges import BadgeAdminError, decide

    from .proposals import APPROVER_ROLES, _approver_role
    from .slack_accounts import account_for_slack_id

    if not enabled():
        raise BadgeAdminError("badges_disabled", 503)
    try:
        action = verify_token(token)
    except BadgeActionTokenError as exc:
        raise BadgeAdminError(exc.code, 403) from None
    try:
        expected = str(UUID(str(proposal_id)))
    except (TypeError, ValueError):
        raise BadgeAdminError("not_found", 404) from None
    if (action.proposal_id != expected or action.decision != decision
            or action.recipient_slack_id != str(slack_user_id or "")):
        raise BadgeAdminError("invalid_token", 403)
    approver = account_for_slack_id(action.recipient_slack_id)
    if approver is None:
        raise BadgeAdminError("account_not_found", 404)
    if _approver_role(approver) not in APPROVER_ROLES:
        raise BadgeAdminError("not_permitted", 403)
    try:
        return decide(approver, expected, decision, None)
    except BadgeAdminError as exc:
        if exc.code == "not_allowed":
            raise BadgeAdminError("not_permitted", 403) from None
        raise
