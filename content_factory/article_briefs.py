"""Personal, revisioned working briefs. An edit never orders work or updates the catalogue.

All reads and writes use a freshly authorised, locked scope. Nothing in a
brief grants authority to spend, publish or change a startup. In particular
the private projection is never an input to an order or the shared bootstrap.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .editorial_catalog import catalog_payload

MAX_BYTES = 32768
MAX_BRIEFS = 100
MAX_REVISION = (1 << 53) - 1
Id = Annotated[str, Field(pattern=r"\S", max_length=512)]
Line = Annotated[str, Field(pattern=r"\S", max_length=1000)]
Version = Annotated[int, Field(ge=1, le=MAX_REVISION)]
Reference = Annotated[int, Field(ge=0, le=MAX_REVISION)]


class BriefError(ValueError):
    """A requester-safe failure. Keep conflict values out of exception messages."""

    def __init__(self, status, code, detail, **fields):
        self.status = status
        self.payload = {"code": code, "detail": detail, **fields}
        super().__init__(code)


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Market(_Closed):
    country: str = Field(pattern=r"^[A-Z]{2}$")
    language: str = Field(pattern=r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$", max_length=32)
    city: str = Field(default="", pattern=r"^$|\S", max_length=200)


class _Selection(_Closed):
    runId: Id | None
    candidateId: Id
    resultRevision: Version | None


class _Reference(_Closed):
    id: Id
    version: Version


class _Author(_Reference):
    name: Id


class _Voice(_Reference):
    label: Id


class _Approved(_Reference):
    mode: Literal["approved"]
    description: str


class _Once(_Closed):
    mode: Literal["article_only"]
    description: str


class _Offer(_Reference):
    mode: Literal["offer"]
    label: Id
    url: str = Field(min_length=1, max_length=2048)


class _NoOffer(_Closed):
    mode: Literal["none"]
    reason: Line


class BriefChanges(_Closed):
    """Sparse input. Identity, operations, confirmations and derived provenance are never writable."""

    initialIdea: str = ""
    reviewTitle: str = ""
    writerNotes: str = Field(default="", max_length=10000)
    privateNotes: str = ""
    selection: _Selection | None = None
    reader: _Approved | _Once | None = None
    researchMarket: _Market | None = None
    articleMarket: _Market | None = None
    author: _Author | None = None
    voice: _Voice | None = None
    ending: _Offer | _NoOffer | None = None
    outline: list[Line] = Field(default_factory=list, max_length=50)
    acceptedProfileRevision: Reference | None = None
    siteRevision: Reference | None = None


def _bytes(value):
    try:
        data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
        encoded = data.encode()
    except (ValueError, TypeError, RecursionError):
        raise BriefError(400, "invalid_brief", "Use valid text and article fields.") from None
    if len(encoded) > MAX_BYTES:
        raise BriefError(400, "brief_too_large", "Shorten the brief before saving.")
    return encoded


def _words(value, field, maximum, *, clear=False):
    text = " ".join(value.split())
    if not text and clear:
        return ""
    label = "title" if field == "reviewTitle" else "reader description"
    if len(text) < 3:
        raise BriefError(400, "too_short", f"Use at least 3 characters for the {label}.", field=field)
    if len(text) > maximum:
        raise BriefError(400, "too_long", f"Use at most {maximum} characters for the {label}.", field=field)
    return text


def _changes(value):
    _bytes(value)
    try:
        data = BriefChanges.model_validate(value).model_dump(exclude_unset=True)
    except ValidationError:
        raise BriefError(400, "invalid_brief", "Check the article fields and try again.") from None
    # PostgreSQL JSONB cannot store NUL. Check parsed values rather than
    # rejecting the literal six-character text "\u0000" in a founder's notes.
    if _has_nul(data):
        raise BriefError(400, "invalid_brief", "Remove null characters from the brief.")
    if "reviewTitle" in data:
        data["reviewTitle"] = _words(data["reviewTitle"], "reviewTitle", 160, clear=True)
    if reader := data.get("reader"):
        reader["description"] = _words(reader["description"], "reader", 280)
    return data


def _has_nul(value):
    if isinstance(value, dict):
        return any(_has_nul(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_nul(item) for item in value)
    return isinstance(value, str) and "\x00" in value


def _not_found():
    return BriefError(404, "brief_not_found", "This article brief is unavailable.")


def _live(row):
    if row is None:
        raise _not_found()
    if row.discarded_at is not None:
        raise BriefError(410, "brief_discarded", "This brief was discarded.",
                         recreateOnStaleSave=False, existingOrdersUnaffected=True)
    return row


def _lookup(scope, brief_id):
    try:
        identifier = UUID(str(brief_id))
    except ValueError:
        raise _not_found() from None
    return _live(scope.find(pk=identifier))


def _revision(row, expected, changes=None):
    if type(expected) is not int or not 1 <= expected <= MAX_REVISION:
        raise BriefError(400, "invalid_revision", "Supply the saved revision of this brief.")
    if row.revision != expected:
        # Generic client support codes can contain error bodies. Keep private
        # text out of conflicts. The author can read the revision to compare.
        differences = [{"field": key}
                       for key, value in (changes or {}).items() if row.content[key] != value]
        raise BriefError(409, "brief_changed", "This brief changed on another device.",
                         expectedRevision=expected, currentRevision=row.revision,
                         differences=differences, actions=["compare", "save_copy"])


def _selection(scope, choice):
    lookup = {field: choice[field] for field in _Selection.model_fields}
    description = lookup["candidateId"].startswith("description:")
    if (description and (lookup["runId"] is not None or lookup["resultRevision"] is not None)
            or not description and (not lookup["runId"] or not lookup["resultRevision"])):
        raise BriefError(400, "invalid_selection", "Choose the original idea from your saved results.")
    selected = scope.resolve_selection(lookup)
    if (not selected or any(selected.get(key) != value for key, value in lookup.items())
            or not isinstance(selected.get("originalTitle"), str) or not selected["originalTitle"].strip()
            or not description and (not isinstance(selected.get("query"), str) or not selected["query"].strip())):
        raise BriefError(409, "selection_changed", "Choose an available idea from your saved results.")
    return {**lookup, "originalTitle": selected["originalTitle"], "query": selected["query"]}


def _check_reader(scope, data, *, reviewing=False):
    reader, ending = data["reader"], data["ending"] or {}
    offer = ending.get("mode") == "offer"
    if not reader or reader["mode"] == "article_only":
        if reader and not scope.can_use_one_off:
            raise BriefError(403, "one_off_reader_forbidden", "You cannot use a one-off reader here.")
        if offer:
            raise BriefError(400, "offer_requires_approved_reader", "Choose an approved reader for this offer.")
        if not reader and reviewing:
            raise BriefError(400, "reader_required", "Choose who this article is for.")
        return
    try:
        catalog = catalog_payload(scope.strategy)
    except ValueError:
        raise BriefError(409, "catalog_unavailable", "Reload your customer profiles and offers.") from None

    def approved(entries, choice):
        return next((entry for entry in entries if entry["id"] == choice["id"]
                     and entry["version"] == choice["version"] and entry["status"] == "approved"), None)

    audience = approved(catalog["audience_options"], reader)
    if not audience or reader["description"] != " ".join((audience.get("description") or audience["reader_task"]).split()):
        raise BriefError(409, "reader_changed", "Choose a current approved reader or use a one-off reader.")
    if offer:
        item = approved(catalog["cta_options"], ending)
        if (not item or reader["id"] not in item["audience_ids"]
                or (data["articleMarket"] or {}).get("country") not in item["countries"]
                or ending["label"] != item["button_text"] or ending["url"] != item["button_href"]):
            raise BriefError(409, "offer_changed", "Choose an approved offer for this reader and country.")
    elif (reviewing or ending) and not audience["allow_no_offer"]:
        raise BriefError(409, "offer_required", "Choose an approved offer for this reader.")


def _merge(scope, previous, changes):
    data = {**previous, **changes}
    if choice := changes.get("selection"):
        selected = data["selection"] = _selection(scope, choice)
        # A repeated reference in a sparse save is not a new choice. Keep
        # the author's edited title, including a deliberate blank.
        if "reviewTitle" not in changes and selected != previous["selection"]:
            title = " ".join(selected["originalTitle"].split())
            # Keep the original wording for long research results. Require a
            # separate shorter title at review instead of cutting the source.
            data["reviewTitle"] = title if 3 <= len(title) <= 160 else ""
    if "reader" in changes and previous["reader"] != data["reader"]:
        old, new = previous["reader"] or {}, data["reader"] or {}
        if (new.get("id") and new["id"] == old.get("id") and new["version"] == old.get("version")
                and new["description"] != old["description"]):
            data["reader"] = {"mode": "article_only", "description": new["description"]}
        if "ending" not in changes and (previous["ending"] or {}).get("mode") == "offer":
            data["ending"] = None
    if {"reader", "ending", "articleMarket"} & changes.keys():
        _check_reader(scope, data)
    _bytes(data)
    return data


def _saved(scope, row, *, review=False):
    # An order never receives the private projection, even temporarily.
    fields = BriefChanges.model_fields.keys()
    if review:
        fields = fields - {"privateNotes"}
    saved = {
        **{key: deepcopy(row.content[key]) for key in fields}, "id": str(row.pk), "revision": row.revision,
        "ownerId": str(row.owner_id), "organizationId": str(row.organization_id),
        "companyId": str(row.company_id), "companyName": scope.company_name,
        "visibility": "author_only", "savedAt": row.saved_at.isoformat(),
    }
    if not review:
        saved["activeOperations"] = scope.operations(row.pk)
    return saved


class ArticleBriefService:
    """The scope factory rechecks account and startup access on every call."""

    def __init__(self, scope, *, now=lambda: datetime.now(timezone.utc)):
        self._scope = scope
        self._now = now

    def list(self):
        """Return the author's saved briefs in this startup, newest first."""
        with self._scope() as scope:
            return [_saved(scope, row) for row in scope.active()]

    def read(self, brief_id):
        """Return the last acknowledged state, even if a catalogue entry has changed."""
        with self._scope() as scope:
            return _saved(scope, _lookup(scope, brief_id))

    def create(self, key, changes):
        """Retrying the original creation returns today's copy and cannot undo a discard."""
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key):
            raise BriefError(400, "invalid_key", "Supply a valid Idempotency-Key.")
        key_hash = hashlib.sha256(key.encode()).hexdigest()
        body_hash = hashlib.sha256(_bytes(changes)).hexdigest()
        with self._scope(write=True) as scope:
            row = scope.find(create_key_hash=key_hash)
            if row is not None:
                _live(row)
                if row.create_body_hash != body_hash:
                    raise BriefError(409, "brief_key_conflict", "Use a fresh key for a different brief.")
                return _saved(scope, row), False
            if scope.active_count() >= MAX_BRIEFS:
                raise BriefError(409, "brief_limit", "Discard an unused brief before creating another.")
            content = _merge(scope, BriefChanges().model_dump(), _changes(changes))
            row = scope.insert(pk=uuid4(), revision=1, saved_at=self._now(), content=content,
                               create_key_hash=key_hash, create_body_hash=body_hash)
            return _saved(scope, row), True

    def save(self, brief_id, expected_revision, changes):
        """Sparse, conditional edit. A conflict never replaces the other device's data."""
        with self._scope(write=True) as scope:
            row = _lookup(scope, brief_id)
            changes = _changes(changes)
            _revision(row, expected_revision, changes)
            content = _merge(scope, row.content, changes)
            if row.content != content:
                row = scope.replace(row, content=content, saved_at=self._now())
            return _saved(scope, row)

    def discard(self, brief_id, expected_revision):
        """Erase text and the request digest while retaining a key tombstone."""
        with self._scope(write=True) as scope:
            row = _lookup(scope, brief_id)
            _revision(row, expected_revision)
            now = self._now()
            row = scope.replace(row, content={}, create_body_hash=None, discarded_at=now, saved_at=now)
            return {"id": str(row.pk), "revision": row.revision, "discardedAt": now.isoformat()}

    def resolve_review(self, brief_id, expected_revision):
        """Return the exact article review, without scratch notes or other orders.

        Call inside the admission transaction. Admission still owns live
        profile, site, author, voice, eligibility and charge checks.
        """
        with self._scope(write=True) as scope:
            row = _lookup(scope, brief_id)
            _revision(row, expected_revision)
            data = row.content
            _words(data["reviewTitle"], "reviewTitle", 160)
            _check_reader(scope, data, reviewing=True)
            if data["selection"] and _selection(scope, data["selection"]) != data["selection"]:
                raise BriefError(409, "selection_changed", "Review the changed idea.")
            return _saved(scope, row, review=True)


def article_brief_service(context, user):
    """Build a service for an authenticated caller's explicit FounderCompanyContext."""
    from .article_briefs_store import locked_briefs, open_briefs

    def scope(*, write=False):
        return locked_briefs(context, user, write=True) if write else open_briefs(context, user)
    return ArticleBriefService(scope)
