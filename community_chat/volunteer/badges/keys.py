"""Receipt keys, kinds, statuses and the status machine for badge rows.

All badge rows are ``VolunteerSourceReceipt`` rows with ``origin=ORIGIN``. The
unique ``(community, source_key)`` constraint is the idempotency guarantee.
"""

import re

ORIGIN = "volunteer_badges"

GRANT_KIND = "badge_grant"
TIER_KIND = "badge_tier"
PROPOSAL_KIND = "badge_proposal"
PROFILE_KIND = "profile_publication"

AWARDED = "awarded"
REVOKED = "revoked"
PROPOSED = "proposed"
SKIPPED = "skipped"
PUBLISHED = "published"

# Rows written by the engine carry one of these in ``metadata.source``. Rows
# from the reviewed import have no ``source`` key, which means "import".
ENGINE_SOURCES = frozenset({"auto", "approval", "backfill"})

# Metadata keys added after a row is written. They are never part of a row's
# identity, so comparisons (the reviewed import's re-run check) ignore them.
POST_PUBLICATION_KEYS = frozenset({
    "seen_at", "member_visibility", "revoked_at", "revoked_reason", "revoked_by",
    "manual_revoke", "history", "dated_by", "dated_with_sha256",
    "revealed_at", "reveal_roo", "reveal_ledger_id",
})

# Allowed status changes per kind. Anything else is a bug.
TRANSITIONS = {
    GRANT_KIND: {AWARDED: frozenset({REVOKED}), REVOKED: frozenset({AWARDED})},
    TIER_KIND: {AWARDED: frozenset({REVOKED}), REVOKED: frozenset({AWARDED})},
    PROPOSAL_KIND: {PROPOSED: frozenset({AWARDED, SKIPPED})},
}
INITIAL_STATUS = {GRANT_KIND: AWARDED, TIER_KIND: AWARDED, PROPOSAL_KIND: PROPOSED}

_BADGE_ID = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
REASON_CODE = re.compile(r"^[a-z][a-z0-9_]{2,63}$")


def can_transition(kind, current, new):
    """Whether a row of ``kind`` may move from ``current`` to ``new``."""
    return new in TRANSITIONS.get(kind, {}).get(current, frozenset())


def _check(user_id, badge_id):
    if type(user_id) is not int or user_id < 1:
        raise ValueError("user_id must be a positive int")
    if not isinstance(badge_id, str) or not _BADGE_ID.match(badge_id):
        raise ValueError("badge_id must look like 'track.name'")


def grant_key(user_id, badge_id):
    """``volunteer-badge:{user}:{badge}``, the key the reviewed import also uses."""
    _check(user_id, badge_id)
    return f"volunteer-badge:{user_id}:{badge_id}"


def tier_key(user_id, badge_id, threshold):
    """``volunteer-badge-tier:{user}:{badge}:{threshold}`` (the value, not its index)."""
    _check(user_id, badge_id)
    if type(threshold) is not int or threshold < 1:
        raise ValueError("threshold must be a positive int")
    return f"volunteer-badge-tier:{user_id}:{badge_id}:{threshold}"


def tier_prefix(user_id, badge_id):
    """Prefix shared by every tier key of one member's badge."""
    _check(user_id, badge_id)
    return f"volunteer-badge-tier:{user_id}:{badge_id}:"


def proposal_key(user_id, badge_id, number):
    """``volunteer-badge-proposal:{user}:{badge}:{n}``; ``n`` counts from 1."""
    _check(user_id, badge_id)
    if type(number) is not int or number < 1:
        raise ValueError("number must be a positive int")
    return f"volunteer-badge-proposal:{user_id}:{badge_id}:{number}"


def proposal_prefix(user_id, badge_id):
    """Prefix shared by every proposal key of one member's badge."""
    _check(user_id, badge_id)
    return f"volunteer-badge-proposal:{user_id}:{badge_id}:"


def profile_key(user_id):
    """``volunteer-profile:{user}``, the reviewed profile publication."""
    if type(user_id) is not int or user_id < 1:
        raise ValueError("user_id must be a positive int")
    return f"volunteer-profile:{user_id}"


def identity_metadata(metadata, *, keep_awarded_on=True):
    """Metadata without post-publication keys, for identity comparisons."""
    if not isinstance(metadata, dict):
        return {}
    # The dating pass (``date_volunteer_badges``) adds ``awarded_on`` with its
    # ``awarded_on_source``; a manifest without a date ignores both.
    skip = POST_PUBLICATION_KEYS if keep_awarded_on else POST_PUBLICATION_KEYS | {"awarded_on", "awarded_on_source"}
    return {key: value for key, value in metadata.items() if key not in skip}


def is_engine_row(metadata):
    """Whether a row was written by the engine (not the reviewed import)."""
    return isinstance(metadata, dict) and metadata.get("source") in ENGINE_SOURCES
