"""Rule ``founder.startup_details_confirmed`` (``startup.details``, Auto+ state rule)."""

import re
from datetime import timedelta

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from community_chat.tests import badge_rule_factories as f
from community_chat.tests.badge_rule_support import BASE, SETTINGS, UNTIL, badge_rows, live_engine, make_user
from community_chat.volunteer.badges.rules import REGISTRY
from community_chat.volunteer.badges.rules.base import local_date


@override_settings(**SETTINGS)
class StartupDetailsConfirmedRuleTests(TestCase):
    rule = REGISTRY["founder.startup_details_confirmed"]

    def scan(self, after=None, limit=500, until=UNTIL):
        return self.rule.scan(after=after, until=until, limit=limit)

    def test_the_confirmer_hits_dated_by_confirmed_at(self):
        member = make_user()
        config = f.details_confirmed(member, BASE)
        hits = self.scan()[0]
        self.assertEqual([(hit.user_id, hit.badge_id) for hit in hits], [(member.pk, "startup.details")])
        self.assertEqual(local_date(hits[0].became_true_at), local_date(BASE))
        self.assertEqual(hits[0].evidence_ref, f"content_factory.organizationcontentconfig:{config.pk}")

    def test_a_confirmation_naming_nobody_never_counts(self):
        f.details_confirmed(make_user(), BASE, confirmed_by=False)
        self.assertEqual(self.scan()[0], [])

    def test_a_test_organisation_never_counts(self):
        member = make_user()
        config = f.details_confirmed(member, BASE)
        with override_settings(FOUNDER_TEST_ORGANIZATION_IDS=str(config.organization_id)):
            self.assertEqual(self.scan()[0], [])

    def test_a_future_or_bad_date_is_dated_when_noticed(self):
        member = make_user()
        f.details_confirmed(member, UNTIL + timedelta(days=3))
        hits = self.scan()[0]
        self.assertLess(hits[0].became_true_at, UNTIL)

    def test_the_pointer_pages_and_wraps(self):
        configs = [f.details_confirmed(make_user(), BASE) for _ in range(3)]
        hits, cursor, more = self.scan(after=(BASE, configs[0].pk - 1), limit=2)
        self.assertEqual((len(hits), cursor[1], more), (2, configs[1].pk, True))
        hits, cursor, more = self.scan(after=cursor, limit=2)
        self.assertEqual((len(hits), cursor[1], more), (1, None, False))

    def test_query_budget_is_flat_and_reads_json_by_key_only(self):
        def measure(rows):
            first = None
            for _ in range(rows):
                config = f.details_confirmed(make_user(), BASE)
                first = first or config
            with CaptureQueriesContext(connection) as queries:
                self.scan(after=(BASE, first.pk - 1))
            return queries.captured_queries

        small, large = measure(2), measure(9)
        self.assertEqual(len(small), len(large))
        table = self.rule.source_model()._meta.db_table
        # The shared test-organisation lookup (``test_organization_ids``) is not this rule's read.
        selects = [q["sql"] for q in large if f'FROM "{table}"' in q["sql"] and "test_organization" not in q["sql"]]
        self.assertTrue(selects)
        for sql in selects:
            self.assertIn("LIMIT", sql)
            head = sql.split(" FROM ", 1)[0]
            # Key lookups are allowed; the whole column never is.
            head = re.sub(r"JSON_\w+\(\"[^\"]+\"\.\"[^\"]+\", '[^']*'\)", "", head)
            head = re.sub(r"\"[^\"]+\"\.\"[^\"]+\" #?->>? '[^']*'", "", head)
            self.assertNotIn(f'"{table}"."pillar_strategy",', head)
            self.assertFalse(head.rstrip().endswith(f'"{table}"."pillar_strategy"'))

    def test_live_run_writes_once(self):
        member = make_user()
        f.details_confirmed(member, BASE)
        live_engine(self.rule)
        grant = badge_rows("startup.details").get(actor_id=member.pk, kind="badge_grant")
        self.assertEqual((grant.metadata["source"], grant.metadata["awarded_on"]), ("auto", local_date(BASE).isoformat()))
        self.assertNotIn("created", live_engine(self.rule).counts)
