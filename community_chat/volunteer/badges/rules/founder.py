"""Founder journey rules (``founder.*``). First wave (B6): four rules; wave 2 (B10): the other fifteen.

Startup-attributed facts (an organisation's first live article) go to the
startup's people at the moment the fact became true: active
``StartupMembership`` rows of the shared-access company, otherwise the legacy
``VibeRaisingCompany.profile.user``. Test organisations are excluded in SQL.
"""

from datetime import timedelta

from django.db.models import CharField, Exists, F, OuterRef, Q, Value

from content_factory.founder_test_orgs import exclude_test_orgs, test_organization_ids

from .base import (
    FirstRule, Hit, QualifyingStateRule, Reversal, ReversibleCountRule, ReversibleFirstRule, ReversibleProgressRule,
    Rule, Source, SourceRule, STATE_EPOCH, earlier_holders, first_rows, keyset, keyset_values, local_date, page, reason_for,
)

SHARED_STATUSES = ("community", "public")
SECURITY_STATUSES = ("charged", "started")


def startup_people(facts):
    """Return the people with a proven tenure at each organisation fact."""
    tenures = startup_tenures({org for org, _ in facts})
    return {(org, at): {user for user, intervals in tenures.get(org, {}).items()
                        if any(_within(at, start, end) for start, end in intervals)} for org, at in facts}


class StartupAdded(Rule):
    """``startup.add``: the member's first open, non-test startup (``VibeRaisingCompany.profile.user``)."""

    id = "founder.startup_added"
    version = 1
    badge_ids = ("startup.add",)

    def source_model(self):
        from founder_tools.models import VibeRaisingCompany

        return VibeRaisingCompany

    def qualifying(self, test_ids):
        query = self.source_model().objects.filter(profile__user__isnull=False, closed_at__isnull=True)
        return exclude_test_orgs(query, ids=test_ids)

    def scan(self, *, after, until, limit):
        base = self.qualifying(test_organization_ids())
        rows = list(keyset(base, "created_at", after, until).values("pk", "created_at", "profile__user_id")[:limit + 1])
        rows, cursor, more = page(rows, limit, "created_at")
        earlier = earlier_holders(base, "profile__user_id", "created_at", rows, "profile__user_id", "created_at")
        hits = [
            Hit(row["profile__user_id"], "startup.add", None, row["created_at"],
                f"founder_tools.viberaisingcompany:{row['pk']}", reason_for("startup.add"))
            for row in first_rows(rows, "profile__user_id", earlier)
        ]
        return hits, cursor, more


class FirstLiveArticle(Rule):
    """``articles.page``: an organisation's first live article, to its people at that moment."""

    id = "founder.first_live_article"
    version = 2
    badge_ids = ("articles.page",)

    def source_model(self):
        from content_factory.models import WrittenArticle

        return WrittenArticle

    def scan(self, *, after, until, limit):
        base = exclude_test_orgs(
            self.source_model().objects.filter(live_verified_at__isnull=False), ids=test_organization_ids(),
        )
        rows = list(keyset(base, "live_verified_at", after, until)
                    .values("pk", "live_verified_at", "organization_id")[:limit + 1])
        rows, cursor, more = page(rows, limit, "live_verified_at")
        earlier = earlier_holders(base, "organization_id", "live_verified_at", rows, "organization_id",
                                  "live_verified_at")
        firsts = first_rows(rows, "organization_id", earlier)
        people = startup_people([(row["organization_id"], row["live_verified_at"]) for row in firsts])
        hits, seen = [], set()
        for row in firsts:
            for user_id in sorted(people[(row["organization_id"], row["live_verified_at"])]):
                if user_id in seen:
                    continue
                seen.add(user_id)
                hits.append(Hit(user_id, "articles.page", None, row["live_verified_at"],
                                f"content_factory.writtenarticle:{row['pk']}", reason_for("articles.page")))
        return hits, cursor, more


class SecurityCheckDelivered(Rule):
    """``security.scan``: the member's first real, delivered, unrefunded security check."""

    id = "founder.security_check_delivered"
    version = 1
    badge_ids = ("security.scan",)

    def source_model(self):
        from roo.cybertest_models import CybertestCheckout

        return CybertestCheckout

    def qualifying(self):
        return self.source_model().objects.filter(
            user__isnull=False, test_mode=False, parent_checkout__isnull=True, settled_at__isnull=False,
            audit_id__isnull=False, status__in=SECURITY_STATUSES, refund_ledger__isnull=True,
            delivery_evidence__report__persisted=True,
        )

    def scan(self, *, after, until, limit):
        base = self.qualifying()
        rows = list(keyset(base, "settled_at", after, until).values("pk", "settled_at", "user_id")[:limit + 1])
        rows, cursor, more = page(rows, limit, "settled_at")
        earlier = earlier_holders(base, "user_id", "settled_at", rows, "user_id", "settled_at")
        hits = [
            Hit(row["user_id"], "security.scan", None, row["settled_at"],
                f"roo.cybertestcheckout:{row['pk']}", reason_for("security.scan"))
            for row in first_rows(rows, "user_id", earlier)
        ]
        return hits, cursor, more

    def reversals(self, *, holders):
        """Refunded or cancelled: the holder has no qualifying check left."""
        user_ids = {user_id for user_id, _, _ in holders}
        if not user_ids:
            return []
        still = set(self.qualifying().filter(user_id__in=sorted(user_ids)).values_list("user_id", flat=True))
        return [Reversal(user_id, badge_id, tier, "refunded")
                for user_id, badge_id, tier in holders if user_id not in still]


class PulseShared(Rule):
    """``pulse.first``: the member's first monthly update approved for the community or the public."""

    id = "founder.pulse_shared"
    version = 1
    badge_ids = ("pulse.first",)

    def source_model(self):
        from startup_updates.models import MonthlyUpdateApproval

        return MonthlyUpdateApproval

    def qualifying(self, test_ids):
        from django.db.models import Q

        shared = Q()
        for audience in SHARED_STATUSES:
            # A text match on the quoted value, which works on every backend and
            # never selects the JSON column; "just_me" alone never matches.
            shared |= Q(audience_visibility__icontains=f'"{audience}"')
        query = self.source_model().objects.filter(shared, actor__isnull=False)
        return exclude_test_orgs(query, field="revision__draft__organization_id", ids=test_ids)

    def scan(self, *, after, until, limit):
        base = self.qualifying(test_organization_ids())
        rows = list(keyset(base, "approved_at", after, until).values("pk", "approved_at", "actor_id")[:limit + 1])
        rows, cursor, more = page(rows, limit, "approved_at")
        earlier = earlier_holders(base, "actor_id", "approved_at", rows, "actor_id", "approved_at")
        hits = [
            Hit(row["actor_id"], "pulse.first", None, row["approved_at"],
                f"startup_updates.monthlyupdateapproval:{row['pk']}", reason_for("pulse.first"))
            for row in first_rows(rows, "actor_id", earlier)
        ]
        return hits, cursor, more


RULES = (StartupAdded(), FirstLiveArticle(), SecurityCheckDelivered(), PulseShared())


# ---------------------------------------------------------------------------
# Wave 2 (B10): the rest of 01's ``founder.`` rules.
# ---------------------------------------------------------------------------

SETTLE_DAYS = timedelta(days=7)
FINANCE_PROVIDERS = ("stripe", "xero", "bank_feed")
PULSE_ON_TIME_DAYS = 45
SECURITY_REPEAT_DAYS = timedelta(days=30)
RESEARCH_WEEK = timedelta(days=7)


def _model(app_label, name):
    from django.apps import apps

    return lambda: apps.get_model(app_label, name)


def _not_test(query, field="organization_id"):
    return exclude_test_orgs(query, field=field, ids=test_organization_ids())


def startup_tenures(org_ids):
    """Recover prior closed intervals from the event log and the latest interval from the membership row.

    Rejoining overwrites the snapshot. A join event lacking its corresponding removal
    cannot establish an older, closed interval. The legacy owner fallback applies only
    to organisations without a shared-access company.
    """
    from founder_tools.models import StartupMembership, StartupMembershipEvent, VibeRaisingCompany

    org_ids = {org for org in org_ids if org is not None}
    result = {}
    companies = VibeRaisingCompany.objects.filter(organization_id__in=org_ids)
    shared, legacy = {}, []
    for row in keyset_values(companies, ("organization_id", "membership_policy", "profile__user_id", "closed_at")):
        if row["membership_policy"] == VibeRaisingCompany.SHARED_ACCESS:
            shared[row["pk"]] = (row["organization_id"], row["closed_at"])
        elif row["profile__user_id"] is not None:
            legacy.append((row["organization_id"], row["profile__user_id"], row["closed_at"]))
    shared_orgs = {org for org, _ in shared.values()}
    for org, owner, end in legacy:
        if org not in shared_orgs:
            result.setdefault(org, {}).setdefault(owner, []).append((None, end))

    if not shared:
        return result
    # The latest snapshot is authoritative, including imports with no event trail.
    # Keep its start so slight differences between event-write and effective times
    # never extend an older interval through a removal or twice-count the latest one.
    latest = {}
    members = StartupMembership.objects.filter(company_id__in=shared)
    for row in keyset_values(members, ("company_id", "user_id", "joined_at", "removed_at")):
        company, user = row["company_id"], row["user_id"]
        start, end = row["joined_at"], row["removed_at"]
        org, closed_at = shared[company]
        latest[(company, user)] = start
        if closed_at is not None and (end is None or closed_at < end):
            end = closed_at
        if end is None or start < end:
            result.setdefault(org, {}).setdefault(user, []).append((start, end))

    events = StartupMembershipEvent.objects.filter(
        company_id__in=shared, subject_id__isnull=False, kind__in=("joined", "rejoined", "removed"),
    )
    previous_key, opened = None, None
    for row in keyset_values(events, ("kind",), order=("company_id", "subject_id", "created_at", "pk")):
        company, user, kind, at = row["company_id"], row["subject_id"], row["kind"], row["created_at"]
        key = (company, user)
        if key != previous_key:
            previous_key, opened = key, None
        current_start = latest.get(key)
        if current_start is None or at >= current_start:
            continue
        if kind in ("joined", "rejoined"):
            opened = at
        elif opened is not None:
            org, closed_at = shared[company]
            end = min(at, closed_at) if closed_at is not None else at
            if opened < end:
                result.setdefault(org, {}).setdefault(user, []).append((opened, end))
            opened = None
    return result


def _within(moment, start, end):
    return (start is None or start <= moment) and (end is None or moment < end)


class OrgFirstRule(FirstRule):
    """A single badge for an organisation's first qualifying fact, to the startup's people at that moment.

    The source's ``user`` is the organisation id; ``scan`` keeps each
    organisation's first row and expands it with ``startup_people``.
    """

    version = 2

    def scan(self, *, after, until, limit):
        org_hits, cursor, more = super().scan(after=after, until=until, limit=limit)
        people = startup_people([(hit.user_id, hit.became_true_at) for hit in org_hits])
        hits, seen = [], set()
        for hit in org_hits:
            for user_id in sorted(people[(hit.user_id, hit.became_true_at)]):
                if user_id not in seen:
                    seen.add(user_id)
                    hits.append(Hit(user_id, self.badge, None, hit.became_true_at, hit.evidence_ref, hit.public_reason))
        return hits, cursor, more


class OrgTenureCountRule(SourceRule):
    """Tiers for an organisation's distinct units, counted per person over their tenure.

    The source's ``user`` is the organisation id. For each page row, each
    person who was one of the startup's people at that moment is counted the
    distinct units of that organisation dated inside their tenure, up to and
    including the row. A tier is reached at the row that makes the count. A
    person's count is the highest among their startups because each startup
    is counted on its own and the engine keeps the first crossing. Not
    reversible (01: kept).
    """

    version = 2

    tiered_badge = ""

    @property
    def badge_ids(self):
        return (self.tiered_badge,)

    def qualifies(self, row):
        """Further Python-side condition on a normalised row (default: every row)."""
        return True

    def org_history(self, org_ids, upto):
        """Stream ordered facts in bounded keyset pages, including facts after the earliest 500."""
        source = self.sources()[0]
        query = source.query().filter(**{f"{source.user}__in": org_ids, f"{source.ts}__lte": upto})
        fields = ["pk", source.ts, source.user] + [name for name in (source.unit, *source.extra)
                                                   if name and name not in ("pk", source.ts, source.user)]
        for row in keyset_values(query, fields, order=(source.ts, "pk")):
            item = dict(pk=row["pk"], ts=row[source.ts], unit=row[source.unit] if source.unit else row["pk"],
                        **{name: row[name] for name in source.extra})
            if self.qualifies(item):
                yield row[source.user], item


    def scan(self, *, after, until, limit):
        from ..catalogue import tiers

        rows, cursor, more = self.page_rows(after=after, until=until, limit=limit)
        page = {row["pk"]: row for row in rows if row["user_id"] is not None and self.qualifies(row)}
        if not page:
            return [], cursor, more
        orgs = {row["user_id"] for row in page.values()}
        tenures = startup_tenures(orgs)
        thresholds = set(tiers(self.tiered_badge))
        highest = max(thresholds)
        counts, hits = {}, []
        for org, fact in self.org_history(orgs, max(row["ts"] for row in page.values())):
            for user_id, intervals in tenures.get(org, {}).items():
                units = counts.setdefault((org, user_id), set())
                if len(units) >= highest or fact["unit"] in units:
                    continue
                if not any(_within(fact["ts"], start, end) for start, end in intervals):
                    continue
                units.add(fact["unit"])
                row = page.get(fact["pk"])
                if row is not None and len(units) in thresholds:
                    hits.append(Hit(user_id, self.tiered_badge, len(units), row["ts"], row["ref"],
                                    reason_for(self.tiered_badge, len(units))))
        return hits, cursor, more


def _membership_kept():
    """A joiner still on the team, or removed 7 or more days after joining."""
    from founder_tools.models import StartupMembership

    return StartupMembership.objects.filter(
        Q(removed_at__isnull=True) | Q(removed_at__gte=F("joined_at") + SETTLE_DAYS),
    ).exclude(source__in=("creation", "account_merge"))


def _independent(subject, joined):
    """The joiner has activity of their own: a device verified before the join, or another badge."""
    from community_chat.models import CommunityChatDevice
    from community_chat.volunteer.access import community_id
    from community_chat.volunteer.badges import keys
    from community_chat.volunteer.models import VolunteerSourceReceipt

    device = CommunityChatDevice.objects.filter(
        user_id=OuterRef(subject), status="verified", verified_at__lt=OuterRef(joined),
    )
    award = VolunteerSourceReceipt.objects.filter(
        community=community_id(), origin=keys.ORIGIN, kind=keys.GRANT_KIND,
        status=keys.AWARDED, actor_id=OuterRef(subject),
    ).exclude(metadata__badge_id="startup.team")
    return Q(Exists(device)) | Q(Exists(award))


class StartupTeammatesJoined(ReversibleCountRule):
    """``startup.team`` tiers 1 and 3: distinct teammates who joined after the member brought them in.

    Two sources: a ``joined`` membership event with the member as actor, and
    an accepted email invitation from the member. A joiner counts only with
    independent activity, never as themselves, and not through a ``creation``
    or ``account_merge`` membership. Removal within 7 days undoes it.
    """

    id = "founder.startup_teammates_joined"
    version = 2
    tiered_badge = "startup.team"
    reason_code = "teammate_removed"

    def _events(self):
        from founder_tools.models import StartupMembershipEvent

        kept = _membership_kept().filter(company_id=OuterRef("company_id"), user_id=OuterRef("subject_id"))
        return (StartupMembershipEvent.objects.filter(kind="joined", actor__isnull=False, subject__isnull=False)
                .exclude(subject_id=F("actor_id")).filter(Exists(kept))
                .filter(_independent("subject_id", "created_at")))

    def _invitations(self):
        from founder_tools.models import StartupTeamInvitation

        kept = _membership_kept().filter(company_id=OuterRef("company_id"), user_id=OuterRef("accepted_by_id"))
        return (StartupTeamInvitation.objects.filter(
            inviter__isnull=False, accepted_by__isnull=False, accepted_at__isnull=False,
        ).exclude(accepted_by_id=F("inviter_id")).filter(Exists(kept))
            .filter(_independent("accepted_by_id", "accepted_at")))

    def sources(self):
        return (
            Source("founder_tools.startupmembershipevent", _model("founder_tools", "StartupMembershipEvent"),
                   self._events, ts="created_at", user="actor_id", unit="subject_id"),
            Source("founder_tools.startupteaminvitation", _model("founder_tools", "StartupTeamInvitation"),
                   self._invitations, ts="accepted_at", user="inviter_id", unit="accepted_by_id"),
        )

    def scan_live(self, *, after, until, limit):
        """Rotate through qualifying inviters, including joiners verified after the original join."""
        last = int(after[1]) if after and after[1] is not None and after[0] == STATE_EPOCH else 0
        events, invitations = self.sources()
        candidates = []
        for source in (events, invitations):
            candidates.append(source.query().filter(**{
                f"{source.user}__gt": last, f"{source.ts}__lt": until,
            }).annotate(member_id=F(source.user)).order_by().values_list("member_id", flat=True))
        ids = list(candidates[0].union(candidates[1]).order_by("member_id")[:limit + 1])
        more = len(ids) > limit
        ids = ids[:limit]
        units = self.counted(set(ids), upto=until - timedelta(microseconds=1))
        hits = []
        for user_id in ids:
            history = units.get(user_id, [])
            for badge_id, threshold, tier in self.targets():
                if len(history) >= threshold:
                    at, subject_id = history[threshold - 1]
                    hits.append(Hit(user_id, badge_id, tier, at,
                                    f"founder_tools.teammate:{user_id}:{subject_id}", reason_for(badge_id, tier)))
        return hits, (STATE_EPOCH, str(ids[-1]) if more else None), more


class StartupAbnVerified(OrgFirstRule):
    """``startup.abn``: a startup's ABN verified, to its people at that moment."""

    id = "founder.startup_abn_verified"
    badge = "startup.abn"

    def sources(self):
        return (Source("founder_tools.viberaisingcompany", _model("founder_tools", "VibeRaisingCompany"),
                       lambda: _not_test(_model("founder_tools", "VibeRaisingCompany")().objects.filter(
                           abr_verified_at__isnull=False, organization__isnull=False)),
                       ts="abr_verified_at", user="organization_id"),)


class WebsiteGithubConnected(ReversibleFirstRule):
    """``articles.connect``: the member authorised a GitHub website connection, not undone within 7 days."""

    id = "founder.website_github_connected"
    badge = "articles.connect"
    reason_code = "disconnected"

    def sources(self):
        model = _model("content_factory", "WebsiteConnection")
        return (Source("content_factory.websiteconnection", model,
                       lambda: _not_test(model().objects.filter(authorized_by__isnull=False).filter(
                           Q(disconnected_at__isnull=True) | Q(disconnected_at__gte=F("created_at") + SETTLE_DAYS))),
                       ts="created_at", user="authorized_by_id"),)


class LiveArticles(OrgTenureCountRule):
    """``articles.many`` tiers 5, 10 and 25: live articles published while the member was on the team."""

    id = "founder.live_articles"
    tiered_badge = "articles.many"

    def sources(self):
        model = _model("content_factory", "WrittenArticle")
        return (Source("content_factory.writtenarticle", model,
                       lambda: _not_test(model().objects.filter(live_verified_at__isnull=False)),
                       ts="live_verified_at", user="organization_id"),)


class ArticleReviewComment(FirstRule):
    """``articles.review``: a review comment on a run of an organisation the member belongs to."""

    id = "founder.article_review_comment"
    badge = "articles.review"

    version = 2

    def _comments(self):
        from django.db.models import Subquery
        from founder_tools.models import StartupMembership, StartupMembershipEvent, VibeRaisingCompany

        model = _model("content_factory", "VibeMarketingComponentComment")()
        companies = VibeRaisingCompany.objects.filter(organization_id=OuterRef("run__organization_id"))
        shared = companies.filter(membership_policy=VibeRaisingCompany.SHARED_ACCESS)
        legacy_owner = companies.filter(profile__user_id=OuterRef("actor_id")).filter(
            Q(closed_at__isnull=True) | Q(closed_at__gt=OuterRef("created_at")))
        members = StartupMembership.objects.filter(
            company__organization_id=OuterRef("run__organization_id"), user_id=OuterRef("actor_id"),
            company__membership_policy=VibeRaisingCompany.SHARED_ACCESS,
        ).filter(Q(company__closed_at__isnull=True) | Q(company__closed_at__gt=OuterRef("created_at")))
        current = members.filter(joined_at__lte=OuterRef("created_at")).filter(
            Q(removed_at__isnull=True) | Q(removed_at__gt=OuterRef("created_at")))
        # For a comment predating the current snapshot, show that a real join
        # and subsequent removal bracket the comment, matching startup_tenures().
        at = OuterRef(OuterRef("created_at"))
        events = StartupMembershipEvent.objects.filter(
            company_id=OuterRef("company_id"), subject_id=OuterRef("user_id"),
            kind__in=("joined", "rejoined", "removed"), created_at__lt=OuterRef("joined_at"),
        )
        before = events.filter(created_at__lte=at).order_by("-created_at", "-pk")
        after = events.filter(created_at__gt=at).order_by("created_at", "pk")
        historical = members.filter(joined_at__gt=OuterRef("created_at")).annotate(
            prior_kind=Subquery(before.values("kind")[:1]), next_kind=Subquery(after.values("kind")[:1]),
        ).filter(prior_kind__in=("joined", "rejoined"), next_kind="removed")
        return _not_test(model.objects.filter(actor__isnull=False, run__organization__isnull=False)
                         .filter(Exists(current) | Exists(historical) | (~Exists(shared) & Exists(legacy_owner))),
                         field="run__organization_id")

    def sources(self):
        return (Source("content_factory.vibemarketingcomponentcomment",
                       _model("content_factory", "VibeMarketingComponentComment"), self._comments,
                       ts="created_at", user="actor_id"),)


class ArticleImageSpend(ReversibleFirstRule):
    """``articles.image``: Roo spent on article images, not refunded."""

    id = "founder.article_image_spend"
    badge = "articles.image"
    reason_code = "refunded"

    def sources(self):
        model = _model("roo", "Ledger")
        return (Source("roo.ledger", model, lambda: model().objects.filter(
            user__isnull=False, reference_type="CONTENT_FACTORY_IMAGE", kind="SPEND", service_refunds__isnull=True,
        ), ts="created_at", user="user_id"),)


def _shared_approvals(audiences=SHARED_STATUSES):
    from startup_updates.models import MonthlyUpdateApproval

    shared = Q()
    for audience in audiences:
        shared |= Q(audience_visibility__icontains=f'"{audience}"')
    return _not_test(MonthlyUpdateApproval.objects.filter(shared, actor__isnull=False),
                     field="revision__draft__organization_id")


def _month_end(month):
    following = month.replace(day=28) + timedelta(days=4)
    return following - timedelta(days=following.day)


class PulseSharedMonths(OrgTenureCountRule):
    """``pulse.streak`` tiers 3, 6 and 12: distinct reporting months shared on time.

    An approval counts for its draft's month only when it was made within 45
    days of that month's end (Melbourne dates), so back-months approved in
    one sitting do not count.
    """

    id = "founder.pulse_shared_months"
    tiered_badge = "pulse.streak"

    def sources(self):
        return (Source("startup_updates.monthlyupdateapproval", _model("startup_updates", "MonthlyUpdateApproval"),
                       _shared_approvals, ts="approved_at", user="revision__draft__organization_id",
                       unit="revision__draft__month"),)

    def qualifies(self, row):
        month = row["unit"]
        return month is not None and local_date(row["ts"]) <= _month_end(month) + timedelta(days=PULSE_ON_TIME_DAYS)


class PulsePublic(FirstRule):
    """``pulse.public``: the member's first monthly update approved for the public."""

    id = "founder.pulse_public"
    badge = "pulse.public"

    def sources(self):
        return (Source("startup_updates.monthlyupdateapproval", _model("startup_updates", "MonthlyUpdateApproval"),
                       lambda: _shared_approvals(("public",)), ts="approved_at", user="actor_id"),)


class FinanceConnected(ReversibleFirstRule):
    """``pulse.numbers``: Stripe, Xero or a bank feed connected, not disconnected within 7 days."""

    id = "founder.finance_connected"
    badge = "pulse.numbers"
    reason_code = "disconnected"

    def sources(self):
        model = _model("integrations", "ExternalServiceConnection")
        return (Source("integrations.externalserviceconnection", model, lambda: model().objects.filter(
            user__isnull=False, provider__in=FINANCE_PROVIDERS, status__in=("connected", "syncing"),
        ), ts="created_at", user="user_id"),)

    def keep_sources(self):
        model = _model("integrations", "ExternalServiceConnection")
        return (Source("integrations.externalserviceconnection", model, lambda: model().objects.filter(
            user__isnull=False, provider__in=FINANCE_PROVIDERS,
        ).filter(~Q(status="disconnected") | Q(updated_at__gte=F("created_at") + SETTLE_DAYS)),
            ts="created_at", user="user_id"),)


class PulseSourcesConnected(ReversibleCountRule):
    """``pulse.sources`` tiers 3 and 6: distinct data sources connected (Google counted once).

    A Google sign-in connection counts as ``google_drive``, so it adds one
    source only when there is no Google Drive connection. A source
    disconnected 7 or more days after it was made still counts.
    """

    id = "founder.pulse_sources_connected"
    tiered_badge = "pulse.sources"
    reason_code = "disconnected"

    def sources(self):
        external = _model("integrations", "ExternalServiceConnection")
        google = _model("integrations", "GoogleConnection")
        return (
            Source("integrations.externalserviceconnection", external, lambda: external().objects.filter(
                user__isnull=False,
            ).filter(~Q(status="disconnected") | Q(updated_at__gte=F("created_at") + SETTLE_DAYS)),
                ts="created_at", user="user_id", unit="provider"),
            Source("integrations.googleconnection", google, lambda: google().objects.filter(
                user__isnull=False,
            ).annotate(source_unit=Value("google_drive", output_field=CharField())),
                ts="created_at", user="user_id", unit="source_unit"),
        )


class PulseDocumentUploaded(FirstRule):
    """``pulse.docs``: the member's first Pulse document that was not rejected as an error or unsupported."""

    id = "founder.pulse_document_uploaded"
    badge = "pulse.docs"

    def sources(self):
        model = _model("startup_updates", "StartupManualDocument")
        return (Source("startup_updates.startupmanualdocument", model, lambda: model().objects.filter(
            created_by__isnull=False,
        ).exclude(extraction_status__in=("error", "unsupported")), ts="created_at", user="created_by_id"),)


def _security_checks(**fields):
    from roo.cybertest_models import CybertestCheckout

    return CybertestCheckout.objects.filter(
        user__isnull=False, test_mode=False, settled_at__isnull=False, audit_id__isnull=False,
        status__in=SECURITY_STATUSES, refund_ledger__isnull=True, **fields,
    )


class SecurityCheckRepeat(ReversibleProgressRule):
    """``security.again``: a second real check, for a different audit, 30 or more days after the first."""

    id = "founder.security_check_repeat"
    version = 2
    badge_ids = ("security.again",)
    reason_code = "refunded"

    def sources(self):
        return (Source("roo.cybertestcheckout", _model("roo", "CybertestCheckout"),
                       lambda: _security_checks(parent_checkout__isnull=True, delivery_evidence__report__persisted=True),
                       ts="settled_at", user="user_id", extra=("audit_id",)),)

    def crossings(self, rows):
        if not rows:
            return []
        first = rows[0]
        for index, row in enumerate(rows[1:], start=1):
            if row["audit_id"] != first["audit_id"] and row["ts"] >= first["ts"] + SECURITY_REPEAT_DAYS:
                return [(index, "security.again", None)]
        return []


class SecurityCheckUpgrade(ReversibleFirstRule):
    """``security.upgrade``: a real, settled, unrefunded upgrade of a real check."""

    id = "founder.security_check_upgrade"
    version = 2
    badge = "security.upgrade"
    reason_code = "refunded"

    def sources(self):
        return (Source("roo.cybertestcheckout", _model("roo", "CybertestCheckout"),
                       lambda: _security_checks(
                           parent_checkout__in=_security_checks(parent_checkout__isnull=True,
                                                                delivery_evidence__report__persisted=True),
                           parent_checkout__user_id=F("user_id"), delivery_evidence__report__persisted=True,
                       ),
                       ts="settled_at", user="user_id"),)


class DailyResearchWeek(FirstRule):
    """``research.daily``: a research automation still active 7 days after it was made.

    The condition becomes true at ``created_at + 7 days`` (the cursor), and
    the status is read when the scan reaches that moment (01: kept after).
    """

    id = "founder.daily_research_week"
    badge = "research.daily"

    def sources(self):
        model = _model("content_factory", "ResearchAutomation")
        return (Source("content_factory.researchautomation", model, lambda: model().objects.filter(
            user__isnull=False, status="active",
        ).annotate(week_at=F("created_at") + RESEARCH_WEEK), ts="week_at", user="user_id"),)


class AiConnectorLinked(FirstRule):
    """``connector.ai``: MLAI connected in an outside AI chat app (an OAuth binding; Dots do not count)."""

    id = "founder.ai_connector_linked"
    badge = "connector.ai"

    def sources(self):
        model = _model("agent_runtime", "AgentOAuthBinding")
        return (Source("agent_runtime.agentoauthbinding", model, lambda: model().objects.filter(
            credential__grant__installation__owner__isnull=False,
        ), ts="created_at", user="credential__grant__installation__owner_id"),)


CONFIRMED = "pillar_strategy__founder_first_profile__confirmedAt"
CONFIRMED_BY = "pillar_strategy__founder_first_profile__confirmedBy"


class StartupDetailsConfirmed(QualifyingStateRule):
    """``startup.details`` (Auto+, state rule): the member finished "Check your details" for their startup.

    ``content_factory.startup_onboarding.confirm()`` saves the confirming
    account as ``confirmedBy`` from B10a (earlier confirmations name nobody
    and never count). The JSON is read through two key lookups only. Dated by
    ``confirmedAt`` (a source date), else when first noticed. Test
    organisations are excluded. Not reversible.
    """

    id = "founder.startup_details_confirmed"
    version = 2
    badge_ids = ("startup.details",)
    fields = ("pk", CONFIRMED, CONFIRMED_BY)

    def source_model(self):
        from content_factory.models import OrganizationContentConfig

        return OrganizationContentConfig

    def qualifying(self):
        return _not_test(self.source_model().objects.filter(
            pillar_strategy__founder_first_profile__has_key="confirmedBy",
        ))

    def hit_for(self, row, noticed):
        from django.utils.dateparse import parse_datetime

        user_id = row[CONFIRMED_BY]
        if type(user_id) is not int or user_id < 1:
            return None
        try:
            at = parse_datetime(str(row[CONFIRMED] or ""))
        except ValueError:
            at = None
        if at is not None and at.tzinfo is not None and at > noticed:
            return None
        date_unknown = at is None or at.tzinfo is None
        if date_unknown:
            at = noticed
        return Hit(user_id, "startup.details", None, at, f"content_factory.organizationcontentconfig:{row['pk']}",
                   reason_for("startup.details"), noticed=date_unknown)


RULES = RULES + (
    StartupTeammatesJoined(), StartupAbnVerified(), WebsiteGithubConnected(), LiveArticles(),
    ArticleReviewComment(), ArticleImageSpend(), PulseSharedMonths(), PulsePublic(), FinanceConnected(),
    PulseSourcesConnected(), PulseDocumentUploaded(), SecurityCheckRepeat(), SecurityCheckUpgrade(),
    DailyResearchWeek(), AiConnectorLinked(), StartupDetailsConfirmed(),
)
