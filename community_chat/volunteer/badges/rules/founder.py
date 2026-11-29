"""Founder journey rules (``founder.*``). First wave: four rules, one badge each.

Startup-attributed facts (an organisation's first live article) go to the
startup's people at the moment the fact became true: active
``StartupMembership`` rows of the shared-access company, otherwise the legacy
``VibeRaisingCompany.profile.user``. Test organisations are excluded in SQL.
"""

from content_factory.founder_test_orgs import exclude_test_orgs, test_organization_ids

from .base import Hit, Reversal, Rule, earlier_holders, first_rows, keyset, page, reason_for

SHARED_STATUSES = ("community", "public")
SECURITY_STATUSES = ("charged", "started")


def startup_people(facts):
    """Map each ``(organization_id, at)`` fact to the user ids of that startup's people at ``at``.

    Three queries whatever the number of facts. A shared-access company uses
    its memberships (joined at or before ``at`` and not removed by then); an
    organisation without one uses its legacy companies' profile owners. A
    company closed at or before ``at`` contributes nobody.
    """
    from founder_tools.models import StartupMembership, VibeRaisingCompany

    org_ids = sorted({org_id for org_id, _ in facts if org_id is not None})
    if not org_ids:
        return {fact: set() for fact in facts}
    companies = list(VibeRaisingCompany.objects.filter(organization_id__in=org_ids).values(
        "pk", "organization_id", "membership_policy", "profile__user_id", "closed_at",
    ))
    shared = {row["pk"]: row for row in companies if row["membership_policy"] == VibeRaisingCompany.SHARED_ACCESS}
    shared_orgs = {row["organization_id"] for row in shared.values()}
    members = {}
    if shared:
        for row in StartupMembership.objects.filter(company_id__in=list(shared)).values(
            "company_id", "user_id", "joined_at", "removed_at",
        ):
            members.setdefault(shared[row["company_id"]]["organization_id"], []).append((row, shared[row["company_id"]]))
    result = {}
    for fact in facts:
        org_id, at = fact
        people = set()
        if org_id in shared_orgs:
            for row, company in members.get(org_id, ()):
                if (row["joined_at"] <= at and (row["removed_at"] is None or row["removed_at"] > at)
                        and (company["closed_at"] is None or company["closed_at"] > at)):
                    people.add(row["user_id"])
        else:
            for company in companies:
                if (company["organization_id"] == org_id and company["profile__user_id"] is not None
                        and (company["closed_at"] is None or company["closed_at"] > at)):
                    people.add(company["profile__user_id"])
        result[fact] = people
    return result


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
    version = 1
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
