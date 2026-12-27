"""An article that was written while we got its website ready, when that website then takes no articles."""
from datetime import timedelta

from django.test import override_settings
from django.utils import timezone

from content_factory.first_article_entitlement import entitlement_payload, entitlement_state
from content_factory.website_models import WebsiteConnection
from founder_articles import runs
from founder_articles.models import Article
from founder_articles.tests.sample import article
from founder_articles.tests.test_unwritten import _WithPoints
from roo.models import Ledger
from website_adapter.models import WebsiteJob, WebsiteSetup
from workflow_runs.models import ContentFactoryRun


@override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=True, ARTICLES_FREE_FIRST_ARTICLE_DAILY_CAP=0)
class NowhereTests(_WithPoints):
    def ready_website(self):
        """A website that we are still getting ready."""
        super().ready_website()
        WebsiteSetup.objects.update(method={}, method_version=0)
        self.connecting = self.connect()

    def connect(self):
        return WebsiteJob.objects.create(connection=WebsiteConnection.objects.get(organization=self.organization), kind=WebsiteJob.CONNECT,
                                         state=WebsiteJob.WORKING)

    def ends(self, problem="outside_system"):
        WebsiteJob.objects.filter(pk=self.connecting.pk).update(state=WebsiteJob.DONE, problem=problem, ended_at=timezone.now())

    def written(self, *, before=False, **how):
        run = self.stopped(status="completed", nothing=False, current_step="finalize", **how)
        if before:
            ContentFactoryRun.objects.filter(pk=run.pk).update(created_at=self.connecting.created_at - timedelta(minutes=1))
        self.found[run.run_id] = {"complete": True, "document": article()}
        self.assertIsNotNone(runs.fetch(run, someone_waits=True))
        return run

    def minutes(self):
        for _ in range(3):
            self.assertEqual(runs.collect()["broken"], 0)

    def says(self):
        return self.home()[2]

    def test_the_points_come_back_once_and_the_draft_stays(self):
        self.written()
        self.written(keyword="city bees")
        self.minutes()
        self.assertEqual(self.balance(), 0)         # We still get the website ready.
        self.ends()
        self.minutes()
        self.assertEqual((self.balance(), Ledger.objects.filter(kind="REFUND").count(), Article.objects.count()), (24, 2, 2))
        self.assertTrue(self.says().endswith("The 24 points for your articles are back."), self.says())

    def test_a_free_article_is_free_again_and_only_once(self):
        run = self.written(free=True)
        self.minutes()
        self.assertEqual(entitlement_state(self.organization, self.user)["status"], "used")
        self.ends()
        self.minutes()
        self.assertTrue(self.says().endswith("You still have your free article."), self.says())
        self.assertEqual((entitlement_state(self.organization, self.user)["status"], entitlement_state(self.organization, self.user)["free"]), ("available", True))
        # The draft is finished, so nothing about it is to be tried again.
        self.assertEqual(entitlement_payload(run), {"entitlementStatus": "consumed", "entitlementRetryAvailable": False})
        self.connecting = self.connect()            # Another try, and a second article that then has nowhere to go.
        self.written(free=True, keyword="city bees")
        self.minutes()
        self.assertEqual(entitlement_state(self.organization, self.user)["status"], "used")
        self.ends("host_takes_nothing")
        self.minutes()
        self.assertEqual((entitlement_state(self.organization, self.user)["status"], Article.objects.count()), ("used", 2))

    def test_who_tries_the_same_website_again_knows_and_pays(self):
        """Otherwise every new try would be a free article."""
        first = self.stopped(status="running", nothing=False)
        self.ends()
        self.connecting = self.connect()
        self.written(keyword="city bees")
        ContentFactoryRun.objects.filter(pk=first.pk).update(status="completed")        # The one from before that is done only now.
        self.found[first.run_id] = {"complete": True, "document": article()}
        self.minutes()
        self.assertEqual(self.balance(), 0)
        self.ends()
        self.minutes()
        self.assertEqual((self.balance(), Article.objects.count()), (12, 2))

    def test_nothing_comes_back_for_an_article_that_had_somewhere_to_go(self):
        self.written(before=True)
        self.ends()
        self.minutes()
        self.assertEqual(self.balance(), 0)
        self.assertNotIn("back.", self.says())
        WebsiteJob.objects.all().delete()
        self.connecting = self.connect()
        self.written(keyword="city bees")
        self.ends("")                               # It is ready.
        WebsiteSetup.objects.update(method={"format": "mlai-method-1"}, method_version=1)
        self.minutes()
        self.assertEqual(self.balance(), 0)

    def test_an_article_that_was_still_being_written_comes_back_once_it_is_there(self):
        run = self.stopped(status="running", nothing=False)
        self.ends()
        self.minutes()
        self.assertEqual(self.balance(), 0)
        ContentFactoryRun.objects.filter(pk=run.pk).update(status="completed")
        self.found[run.run_id] = {"complete": True, "document": article()}
        self.minutes()
        self.assertEqual((self.balance(), Article.objects.count()), (12, 1))

    @override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=False)
    def test_nothing_changes_while_the_rule_is_off(self):
        self.written()
        self.ends()
        self.minutes()
        self.assertEqual(self.balance(), 0)
