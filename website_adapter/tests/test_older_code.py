"""Older code leaves these websites alone. Each of its regular rounds would otherwise read, judge or change them."""
from contextlib import ExitStack
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings

from content_factory import (github_webhook, website_capability_record, website_connection_invariants, website_prepare,
                             website_setup_doctor, website_source_sync)
from content_factory.models import OrganizationContentConfig
from content_factory.website_connections import authority_guard, contract_for
from content_factory.website_contract import WebsiteAuthorityError
from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation, WebsiteConnectionTarget, WebsiteScanSnapshot

from .. import leave_alone
from ..models import WebsiteJob, WebsiteSetup
from .support import App, GitHub, founder, website
from .test_connecting import ON, _Founder

PUSH = {"ref": "refs/heads/main", "after": "a" * 40, "repository": {"id": 42, "full_name": "ada/site"}, "installation": {"id": 123}}


@override_settings(**ON, ARTICLES_SOURCE_SYNC_ENABLED=True)
class RegularRounds(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.website, self.github = website(founder(), blockers=[{"code": "repository_source_changed"}]), GitHub()
        self.github.repository("ada/site", 42)

    def rounds(self):
        """All of them once. What each left behind, or asked GitHub."""
        def left():
            row = WebsiteConnection.objects.values().get()
            return row, WebsiteConnectionOperation.objects.count(), WebsiteScanSnapshot.objects.count(), len(self.github.asked)

        did = {"what is wrong with it": bool(website_connection_invariants.find_violations())}      # First: the others put it right.
        with self.github, ExitStack() as stack:
            for name, each in {
                    "a push": lambda: github_webhook.process_github_event("push", PUSH),
                    "its newest commit": website_source_sync.sweep, "what it can do": website_capability_record.run_capability_record_sweep}.items():
                before = left()
                each()
                did[name] = left() != before
        did["why it isn't ready"] = bool(website_setup_doctor.report()["startups"])
        return did

    def test_they_pass_by_ours_and_only_ours(self):
        self.assertEqual(set(self.rounds().values()), {False})
        self.assertEqual(WebsiteJob.objects.count(), 0)
        WebsiteSetup.objects.all().delete()
        cache.clear()
        acted = self.rounds()
        self.assertEqual(set(acted.values()), {True}, f"the same rounds do something on an older website: {acted}")

    def test_what_older_code_begins_ends_with_one_sentence(self):
        config = OrganizationContentConfig.objects.select_related("website_connection").get()
        guarded = {action: authority_guard(contract_for(self.website), action=action).__enter__ for action in ("setup", "publish", "merge", "preview", "scan")}
        for name, begin in {"prepare": lambda: website_prepare.start_prepare(config), "anything": lambda: leave_alone(self.website), **guarded}.items():
            with self.assertRaises(WebsiteAuthorityError, msg=name) as refused:
                begin()
            self.assertIn("newer way", str(refused.exception), name)
            self.assertEqual(refused.exception.status, 409)
        self.assertEqual((WebsiteConnectionOperation.objects.count(), WebsiteConnection.objects.get().state), (0, "connected"))


@override_settings(**ON)
class OlderDoors(_Founder):
    """An app that doesn't have our screens yet has a page of its own for GitHub, with a list of repositories."""

    def way(self, **asked):
        said = self.app.http.post("/api/v1/my-startup/vibe-marketing/github/connect", {"company_id": str(self.company.pk), "force_reconnect": True,
                                  "returnUrl": f"/my-startup/onboarding?step=repository&company_id={self.company.pk}", **asked}, format="json")
        self.assertEqual(said.status_code, 200, said.content)
        return said.json()["authorizationUrl"]

    def pick(self, repository, app=None):
        app = app or self.app
        with self.github:
            return app.http.put("/api/v1/my-startup/vibe-marketing/github/repository", {"company_id": str(app.company.pk), "githubRepo": repository}, format="json")

    def test_whoever_comes_in_by_them_gets_the_same_website(self):
        self.github.repository("ada/one")
        self.assertEqual(self.app.connect(self.github, way=self.way()), "connected")
        self.assertIn("/my-startup/onboarding?", self.app.landed, "back to the page they came from")
        self.github.repository("ada/two")
        self.assertEqual(self.pick("ada/two").status_code, 200)
        self.assertEqual((self.connection.github_repo, self.jobs(), self.app.website()["state"]),
                         ("ada/two", [("connect", "cancelled"), ("connect", "queued")], "getting_ready"))
        self.assertEqual(self.app.connect(self.github, way=self.way(existing_installation=True), existing_installation=True), "connected")

    def test_a_repository_is_not_unlinked_by_the_older_picker(self):
        self.connected()
        self.assertEqual(self.pick("").status_code, 409)
        self.assertEqual((self.connection.state, self.connection.github_repo), ("connected", "ada/site"))

    def test_an_owner_who_lets_us_in_later_starts_the_work(self):
        self.github.repository("ada/banksia", 7)
        with override_settings(MY_STARTUP_GITHUB_OWNER_REQUESTS_ENABLED=True):
            self.assertEqual(self.app.connect(self.github, setup_action="request"), "owner_approval_requested")
            now = self.app.website()
            self.assertEqual((now["state"], now["button"], now["other"]["does"]), ("not_connected", None, "connect"))
            self.assertIn("has to approve", now["words"])
            with self.github:
                github_webhook.process_github_event("installation", {
                    "action": "created", "installation": {"id": 123, "account": {"login": "ada", "type": "Organization"}}, "requester": {"login": "ada-codes"},
                    "repositories": [{"id": 7, "full_name": "ada/banksia"}]})
        self.assertEqual((self.connection.repository_id, self.jobs(), self.app.website()["state"]), (7, [("connect", "queued")], "getting_ready"))

    def test_a_website_that_got_a_place_for_articles_the_older_way_keeps_it(self):
        with override_settings(WEBSITE_ADAPTER_NEW_CONNECTIONS="off"), patch("content_factory.website_prepare.start_prepare"):
            self.github.repository("ada/banksia")
            self.app.connect(self.github, way=self.way())
        WebsiteConnectionTarget.objects.create(connection=self.connection, target_key="articles", generation=1)
        self.assertEqual(self.app.website(), {"newPath": False})
        with patch("content_factory.website_prepare.start_prepare"):
            self.app.connect(self.github, way=self.way())
        for press in (self.app.say(repository="ada/banksia"), self.app.http.post("/api/v1/my-startup/website/github", {"company_id": str(self.company.pk)}, format="json")):
            self.assertIn(press.status_code, (404, 409))
        self.assertEqual((WebsiteSetup.objects.count(), WebsiteJob.objects.count()), (0, 0))
        WebsiteConnection.objects.update(state="disconnected")
        self.assertEqual(self.app.website()["state"], "not_connected", "after a disconnect it begins on the new path")
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual(self.jobs(), [("connect", "queued")])

    def test_another_founder_can_not_take_it(self):
        self.connected()
        other = founder("bo")
        app = App(other, website(other, repository_id=9, github_repo="bo/site").organization.founder_companies.get())
        self.assertIn(self.pick("ada/site", app).status_code, (400, 403, 409))
        self.assertEqual(app.choose(self.github, "ada/site").status_code, 409)
        self.assertEqual(WebsiteConnection.objects.get(github_repo="ada/site").organization, self.company.organization)
