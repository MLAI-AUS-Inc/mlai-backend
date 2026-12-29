"""Private briefs against disposable ORM rows, including revocation on an open device."""
from datetime import timedelta
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import User
from founder_tools import membership, startup_team
from founder_tools.models import StartupMembership, VibeRaisingProfile
from founder_tools.services import FounderCompanyContext
from roo.models import Ledger
from startup_updates.models import StartupProfile
from workflow_runs.models import ContentFactoryRun

from .article_briefs import BriefError, article_brief_service
from .dispatch_models import ContentFactoryDispatchOutbox
from .founder_journey_testing import make_history_free_org
from .models import PrivateArticleBrief
from .tests_article_briefs_unit import BRIEF, ONCE
from .tests_editorial_catalog_unit import approved_catalog


@override_settings(MY_STARTUP_ARTICLE_BRIEFS_ENABLED=True, MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=True)
class PrivateArticleBriefTests(TestCase):
    def setUp(self):
        self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError("Unexpected HTTP")))
        built = make_history_free_org()
        self.org, self.company, self.user = built.organization, built.company, built.owner
        self.config = built.config
        self.config.pillar_strategy = approved_catalog()
        self.config.save(update_fields=["pillar_strategy"])
        self.context = FounderCompanyContext(self.company.profile, self.company, self.org)
        self.phone = article_brief_service(self.context, self.user)

    def denied(self, status, operation, *args):
        with self.assertRaises(BriefError) as caught:
            operation(*args)
        self.assertEqual(caught.exception.status, status)
        return caught.exception.payload

    def test_two_devices_restore_conflict_and_discard_without_impacting_orders(self):
        original, created = self.phone.create("device-key", BRIEF)
        self.assertTrue(created)
        key = original["id"]
        old = timezone.now() - timedelta(days=3)
        PrivateArticleBrief.objects.filter(pk=key).update(saved_at=old)
        web = article_brief_service(self.context, self.user)
        restored = {**original, "savedAt": old.isoformat()}
        self.assertEqual(web.read(key), restored)
        self.assertEqual(web.create("device-key", BRIEF), (restored, False))
        self.denied(409, web.create, "device-key", {"writerNotes": "Changed"})
        self.assertEqual(PrivateArticleBrief.objects.count(), 1)
        newer = web.save(key, 1, {"reviewTitle": "Growing herbs in pots"})
        conflict = self.denied(409, self.phone.save, key, 1, {"reviewTitle": "Balcony crops"})
        self.assertEqual(conflict["differences"], [{"field": "reviewTitle"}])
        self.denied(409, self.phone.discard, key, 1)
        self.assertEqual(web.list(), [newer])
        run = ContentFactoryRun.objects.create(
            run_id="accepted-order", organization=self.org, domain=self.org.domain,
            workflow="direct_generate", status="queued", run_request={"topic": newer["reviewTitle"]})
        discarded = web.discard(key, 2)
        self.assertEqual(discarded["revision"], 3)
        row = PrivateArticleBrief.objects.get(pk=key)
        self.assertEqual(row.content, {})
        self.assertIsNone(row.create_body_hash)
        self.assertIsNotNone(row.discarded_at)
        self.assertEqual(self.phone.list(), [])
        self.denied(410, self.phone.save, key, 2, BRIEF)
        self.denied(410, self.phone.create, "device-key", BRIEF)
        self.denied(410, self.phone.read, key)
        run.refresh_from_db()
        self.assertEqual((run.status, run.run_request), ("queued", {"topic": newer["reviewTitle"]}))

    def test_database_unique_key_and_company_removal(self):
        self.phone.create("same", {})
        row = PrivateArticleBrief.objects.get()
        with self.assertRaises(IntegrityError), transaction.atomic():
            PrivateArticleBrief.objects.create(owner=self.user, company=self.company, organization=self.org,
                                                create_key_hash=row.create_key_hash, create_body_hash=row.create_body_hash)
        self.company.delete()
        self.assertFalse(PrivateArticleBrief.objects.exists())

    def test_shared_member_private_copy_and_one_off_without_profile_or_spend(self):
        membership.activate_new_company(self.company, self.user)
        other = User.objects.create_user(email="second-gardener@example.test")
        with startup_team._locked(self.org):
            membership.admit(self.company, other, actor=self.user, source="test")
        second = article_brief_service(FounderCompanyContext(None, self.company, self.org), other)
        owner, _ = self.phone.create("same", BRIEF)
        self.assertEqual(second.list(), [])
        self.denied(404, second.read, owner["id"])
        self.denied(404, second.save, owner["id"], 1, {"privateNotes": "Hidden"})
        self.denied(404, second.discard, owner["id"], 1)
        before = self.effects()
        brief, _ = second.create("same", {**BRIEF, "reader": ONCE, "ending": None})
        self.assertNotEqual(owner["id"], brief["id"])
        self.assertEqual(second.list(), [brief])
        self.assertEqual(self.phone.list(), [owner])
        resolved = second.resolve_review(brief["id"], 1)
        self.assertEqual(resolved["reader"], ONCE)
        self.assertNotIn("privateNotes", resolved)
        self.assertEqual(resolved["writerNotes"], BRIEF["writerNotes"])
        self.assertFalse(VibeRaisingProfile.objects.filter(user=other).exists())
        self.assertEqual(before, self.effects())
        with startup_team._locked(self.org):
            member = StartupMembership.objects.get(company=self.company, user=other)
            membership.remove(self.company, member, actor=self.user, now=timezone.now())
        self.denied(404, second.list)
        self.denied(404, second.read, brief["id"])
        self.denied(404, second.resolve_review, brief["id"], 1)
        self.assertEqual(self.phone.read(owner["id"]), owner)
        membership.close(self.company, self.user)
        self.denied(404, self.phone.read, owner["id"])
        self.denied(404, self.phone.create, "same", BRIEF)

    def effects(self):
        self.config.refresh_from_db()
        return (self.config.pillar_strategy, list(StartupProfile.objects.filter(organization=self.org).values()),
                Ledger.objects.count(), ContentFactoryRun.objects.count(), ContentFactoryDispatchOutbox.objects.count())

    def test_no_implicit_profile_or_offer_writes_and_no_stale_catalogue_promotion(self):
        before = self.effects()
        brief, _ = self.phone.create("k", BRIEF)
        changed = self.phone.save(brief["id"], 1, {"reader": {**BRIEF["reader"], "description": ONCE["description"]}})
        self.assertEqual(changed["reader"], ONCE)
        self.assertIsNone(changed["ending"])
        with override_settings(MY_STARTUP_ARTICLE_ONLY_READER_ENABLED=False):
            self.denied(403, self.phone.resolve_review, brief["id"], 2)
        self.assertEqual(self.effects(), before)
        self.phone.save(brief["id"], 2, {"reader": BRIEF["reader"], "ending": BRIEF["ending"]})
        self.config.pillar_strategy["editorial_catalog"]["approval_receipts"]["offer"].clear()
        self.config.save(update_fields=["pillar_strategy"])
        self.denied(409, self.phone.resolve_review, brief["id"], 3)
        self.assertEqual(self.phone.read(brief["id"])["revision"], 3)

    def test_origin_bound_to_actual_run_and_candidate_in_this_organization(self):
        from .research_history import research_run
        run = ContentFactoryRun.objects.create(
            run_id="garden-ideas", organization=self.org, domain=self.org.domain,
            workflow="auto_discovery", status="completed",
            result={"options": [{"id": "idea", "keyword": "shade loving herbs", "title": "Pots for shade"}]})
        result = research_run(self.context, run.run_id)["results"][0]
        selection = {key: result[key] for key in ("candidateId", "runId", "resultRevision")}
        saved, _ = self.phone.create("k", {**BRIEF, "selection": selection})
        self.assertEqual(saved["selection"], {**selection, "originalTitle": "Pots for shade", "query": "shade loving herbs"})
        self.assertEqual(saved["reviewTitle"], BRIEF["reviewTitle"])
        elsewhere = make_history_free_org()
        other_context = FounderCompanyContext(elsewhere.company.profile, elsewhere.company, elsewhere.organization)
        other = article_brief_service(other_context, elsewhere.owner)
        self.denied(409, other.create, "k", {"selection": selection})
        self.denied(404, other.read, saved["id"])
        self.assertEqual(other.list(), [])

    @override_settings(MY_STARTUP_TEAM_ENABLED=True)
    def test_legacy_invitation_does_not_expose_discovery_through_brief_create_or_edit(self):
        from .research_history import research_run
        other = User.objects.create_user(email="invited-writer@example.test")
        self.config.pillar_strategy[startup_team.KEY] = {
            "version": 1, "owner_user_id": self.user.pk, "frozen": False,
            "members": [{"user_id": other.pk, "state": "active", "rights": {}}],
        }
        self.config.save(update_fields=["pillar_strategy"])
        run = ContentFactoryRun.objects.create(
            run_id="restricted-ideas", organization=self.org, domain=self.org.domain,
            workflow="auto_discovery", status="completed",
            result={"options": [{"id": "idea", "keyword": "shade loving herbs", "title": "Pots for shade"}]})
        result = research_run(self.context, run.run_id)["results"][0]
        selection = {key: result[key] for key in ("candidateId", "runId", "resultRevision")}
        context = startup_team.member_context(other, self.company.pk, need="write_articles")
        self.assertIsNotNone(context)
        self.assertIsNone(research_run(context, run.run_id))
        service = article_brief_service(context, other)
        self.denied(409, service.create, "key", {"selection": selection})
        brief, _ = service.create("key", {"reviewTitle": "My own topic"})
        self.denied(409, service.save, brief["id"], 1, {"selection": selection})
        self.assertEqual(service.read(brief["id"]), brief)
