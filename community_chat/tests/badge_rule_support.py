"""Shared fixtures and contract cases for the per-rule badge tests (02 §4.6).

Each ``test_badge_rule_<id>.py`` mixes ``RuleContractCases`` into a
``TestCase`` and supplies ``rule`` and ``create(user, at)`` (one qualifying
source row for that member at that time, returning the row's pk). The mixin
covers: a positive hit with the right ``awarded_on``, cursor monotonicity, the
row cap, ties on time resolved by pk, a flat query budget with bounded SELECTs,
and idempotency through the live engine. Exclusions and reversals stay in each
rule's own file.

Wave-2 rules set three optional attributes: ``expected_badge`` and
``expected_tier`` (the hit one ``create`` call produces, for tiered and
multi-badge rules), and ``scan_from``, the default page start for rules whose
``create`` seeds the earlier units a count needs (seeded before ``scan_from``,
so the contract pages see only the crossing rows). A rule with several
sources returns the tagged key ``"<tag>:<pk>"`` from ``create``.
"""

import re
from datetime import datetime, timedelta, timezone as dt_timezone
from itertools import count

from django.contrib.auth import get_user_model
from django.db import connection, models
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from community_chat.volunteer.access import community_id
from community_chat.volunteer.badges import daily
from community_chat.volunteer.badges.rules.base import local_date
from community_chat.volunteer.badges.state import start_of_local_day, state_for
from community_chat.volunteer.models import BadgeRuleState, VolunteerSourceReceipt

COMMUNITY = "badge-rule-tests"
SETTINGS = dict(COMMUNITY_CHAT_VOLUNTEER_COMMUNITY=COMMUNITY, FOUNDER_TEST_ORGANIZATION_IDS="",
                APPLE_IAP_SANDBOX_ACCOUNT_TOKENS=[])
BASE = datetime(2026, 10, 1, 1, 0, tzinfo=dt_timezone.utc)
UNTIL = datetime(2026, 11, 1, tzinfo=dt_timezone.utc)
_numbers = count(1)


def make_user(name=None, **fields):
    number = next(_numbers)
    return get_user_model().objects.create_user(
        email=f"{name or 'member'}{number}@example.test", first_name=(name or "Member").title(),
        last_name=str(number), **fields,
    )


def organisation(name=None):
    from organizations.models import Organization

    number = next(_numbers)
    return Organization.objects.create(name=name or f"Synthetic {number}", domain=f"synthetic{number}.example.test")


def company_for(user, org=None, **fields):
    """A legacy-access startup owned by ``user`` (creating the founder profile once)."""
    from founder_tools.models import VibeRaisingCompany, VibeRaisingProfile

    profile, _ = VibeRaisingProfile.objects.get_or_create(user=user, defaults=dict(role="founder"))
    org = org or organisation()
    return VibeRaisingCompany.objects.create(profile=profile, organization=org, name=org.name, **fields)


def live_engine(rule, now=None):
    """Run the rule once through the live engine (its ``live_from`` set, auto-grant on)."""
    now = now or timezone.now()
    state = state_for(rule, now)
    BadgeRuleState.objects.filter(pk=state.pk).update(live_from=BASE - timedelta(days=365), cursor_mode="shadow")
    tally = daily._Tally()
    daily.run_rule(rule, now=now, until=start_of_local_day(now), auto_grant=True, tally=tally)
    return tally


def badge_rows(badge_id):
    return VolunteerSourceReceipt.objects.filter(community=community_id(), metadata__badge_id=badge_id)


class RuleContractCases:
    """Contract cases every rule test file runs. Subclasses set ``rule`` and ``create``.

    Decorate the ``TestCase`` with ``override_settings(**SETTINGS)``.
    """

    rule = None
    query_budget = 8
    expected_badge = None
    expected_tier = None
    scan_from = None

    def create(self, user, at):  # pragma: no cover - each rule test supplies it
        raise NotImplementedError

    def tie_key(self, key):
        """The order of two rows at the same time: the typed pk, or ``(tag, typed pk)`` across sources."""
        if getattr(self.rule, "tagged", False):
            tag, _, raw = str(key).partition(":")
            source = next(source for source in self.rule.sources() if source.tag == tag)
            return tag, source.model()._meta.pk.to_python(raw)
        return self.rule.pk_field.to_python(key)

    def cursor_at(self, at):
        """The cursor time a row created at ``at`` gives (a date rule overrides it)."""
        return at

    @property
    def badge(self):
        return self.expected_badge or self.rule.badge_ids[0]

    def scan(self, after=None, limit=500, until=UNTIL):
        if after is None and self.scan_from is not None:
            after = (self.scan_from, None)
        return self.rule.scan(after=after, until=until, limit=limit)

    def test_contract_positive_hit_has_the_right_date(self):
        member = make_user()
        at = datetime(2026, 10, 5, 14, 30, tzinfo=dt_timezone.utc)   # 6 Oct in Melbourne
        pk = self.create(member, at)
        hits, cursor, more = self.scan()
        self.assertEqual([(hit.user_id, hit.badge_id, hit.tier) for hit in hits],
                         [(member.pk, self.badge, self.expected_tier)])
        self.assertEqual(local_date(hits[0].became_true_at).isoformat(), "2026-10-06")
        self.assertIn(str(pk), hits[0].evidence_ref)
        self.assertLessEqual(len(hits[0].evidence_ref), 100)
        self.assertTrue(12 <= len(hits[0].public_reason) <= 280)
        self.assertEqual(cursor[1], self.rule.pk_field.to_python(pk))
        self.assertFalse(more)

    def test_contract_cursor_is_monotonic(self):
        first = make_user()
        self.create(first, BASE)
        hits, cursor, _ = self.scan()
        self.assertEqual([hit.user_id for hit in hits], [first.pk])
        second = make_user()
        self.create(second, BASE + timedelta(hours=1))
        hits, later, _ = self.scan(after=cursor)
        self.assertEqual([hit.user_id for hit in hits], [second.pk])
        self.assertEqual(self.scan(after=later)[0], [])
        self.assertEqual(self.scan(after=cursor, until=BASE + timedelta(minutes=30))[0], [])

    def test_contract_row_cap_pages_rows(self):
        members = [make_user() for _ in range(5)]
        pks = [self.create(member, BASE + timedelta(minutes=index)) for index, member in enumerate(members)]
        hits, cursor, more = self.scan(limit=2)
        self.assertEqual([hit.user_id for hit in hits], [member.pk for member in members[:2]])
        self.assertTrue(more)
        self.assertEqual(cursor, (self.cursor_at(BASE + timedelta(minutes=1)), self.rule.pk_field.to_python(pks[1])))
        hits, cursor, more = self.scan(after=cursor, limit=2)
        self.assertEqual([hit.user_id for hit in hits], [member.pk for member in members[2:4]])
        self.assertTrue(more)
        hits, cursor, more = self.scan(after=cursor, limit=2)
        self.assertEqual([hit.user_id for hit in hits], [members[4].pk])
        self.assertFalse(more)

    def test_contract_ties_on_time_are_resolved_by_pk(self):
        members = [make_user() for _ in range(3)]
        pks = [self.tie_key(self.create(member, BASE)) for member in members]
        order = [member.pk for _, member in sorted(zip(pks, members), key=lambda pair: pair[0])]
        seen, cursor = [], None
        for _ in range(3):
            hits, cursor, _ = self.scan(after=cursor, limit=1)
            seen += [hit.user_id for hit in hits]
        self.assertEqual(seen, order)
        self.assertEqual(self.scan(after=cursor)[0], [])
        # A rewound cursor (pk None) means "from the start of that time".
        self.assertEqual(len(self.scan(after=(BASE, None))[0]), 3)

    def _measure(self, rows, day):
        start = BASE + timedelta(days=day)
        for index in range(rows):
            self.create(make_user(), start + timedelta(minutes=index))
        with CaptureQueriesContext(connection) as queries:
            hits, _, _ = self.scan(after=(start, None), until=start + timedelta(hours=12), limit=500)
        self.assertEqual(len(hits), rows)
        return queries.captured_queries

    def test_contract_query_budget_is_flat_and_bounded(self):
        small = self._measure(2, day=1)
        large = self._measure(9, day=2)
        self.assertEqual(len(small), len(large))
        self.assertLessEqual(len(large), self.query_budget)
        model = self.rule.source_model()
        table = model._meta.db_table
        json_columns = [field.column for field in model._meta.concrete_fields if isinstance(field, models.JSONField)]
        for query in large:
            sql = query["sql"]
            head = sql.split(" FROM ", 1)
            if len(head) < 2 or not head[1].lstrip().startswith(f'"{table}"'):
                continue
            self.assertIn("LIMIT", sql)
            # Key lookups (``column -> 'key'``, ``JSON_EXTRACT(column, '$.key')``) are allowed; the
            # whole column never is.
            selected = re.sub(r"JSON_\w+\(\"[^\"]+\"\.\"[^\"]+\", '[^']*'\)", "", head[0])
            selected = re.sub(r"\"[^\"]+\"\.\"[^\"]+\" #?->>? '[^']*'", "", selected)
            for column in json_columns:
                self.assertNotIn(f'"{table}"."{column}"', selected, sql)

    def test_contract_live_rerun_writes_nothing(self):
        member = make_user()
        self.create(member, BASE)
        first = live_engine(self.rule)
        self.assertEqual(first.counts.get("created"), 1, dict(first.counts))
        kind = "badge_tier" if self.expected_tier is not None else "badge_grant"
        grant = badge_rows(self.badge).get(actor_id=member.pk, kind=kind)
        self.assertEqual(grant.metadata["source"], "auto")
        self.assertEqual(grant.metadata["rule_id"], self.rule.id)
        self.assertEqual(grant.metadata["awarded_on"], local_date(BASE).isoformat())
        rows = badge_rows(self.badge).count()
        again = live_engine(self.rule)
        self.assertNotIn("created", again.counts)
        self.assertEqual(badge_rows(self.badge).count(), rows)

