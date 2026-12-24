"""Founders who connected a website before there was this app. They begin here with one press."""
from unittest.mock import patch
import uuid

from django.test import override_settings

from content_factory import founder_journey, founder_journey_alerts, founder_setup_state
from content_factory.models import OrganizationContentConfig, WrittenArticle
from content_factory.website_connections import contract_for, transition_connection
from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation, WebsiteConnectionTarget
from founder_articles.website import writes_on_new_path
from integrations.models import GitHubInstallation
from workflow_runs.models import ContentFactoryRun

from .. import connecting, on_new_path, publishing
from ..models import WebsiteJob, WebsiteSetup
from .support import App, GitHub, Written, change, founder, startup
from .test_connecting import FOUND, ON, _Founder

ACTIONS = "/api/v1/my-startup/vibe-marketing/website-connection"


class _Before(_Founder):
    """Ada connected ada/site in the spring."""

    def setUp(self):
        super().setUp()
        GitHubInstallation.objects.update(github_user_name="ada", account_login="ada")
        self.github = GitHub("ada")
        self.github.repository("ada/site", 42)
        self.site = self.older(self.user, self.company)

    def older(self, user, company, **values):
        connection = WebsiteConnection.objects.create(**{
            "organization": company.organization, "authorized_by": user, "repository_id": 42, "github_repo": "ada/site", "installation_id": "123", "branch": "main",
            "site_url": company.organization.domain, **values})
        OrganizationContentConfig.objects.create(organization=company.organization, website_connection=connection, github_repo=connection.github_repo,
                                                 github_installation_id=connection.installation_id)
        return connection

    def wrote(self, status, title="How to pitch", number=None):
        slug = title.lower().replace(" ", "-")
        return WrittenArticle.objects.create(
            organization=self.company.organization, title=title, slug=slug, category="guides", primary_keyword=title, publish_status=status, canonical_path=f"/articles/{slug}",
            pr_number=number, pr_url=f"https://github.com/ada/site/pull/{number}" if number else None)

    def run_(self, name, status, workflow="article_system_setup"):
        return ContentFactoryRun.objects.create(run_id=name, organization=self.company.organization, workflow=workflow, status=status, github_repo="ada/site",
                                                run_request={"website_connection_id": str(self.site.pk), "connection_generation": 1})

    def begun(self):
        """The one job that a founder's press asks for."""
        self.assertEqual((self.jobs(), self.app.website()["state"]), ([("connect", "queued")], "getting_ready"))
        return self.connection

    def older_press(self, action):
        """A button in an app that doesn't have our screens yet."""
        with self.github:
            return self.app.http.post(f"{ACTIONS}/{action}", {"company_id": str(self.company.pk), "website_connection_id": str(self.site.pk),
                                                              "connection_generation": self.connection.generation}, format="json")


@override_settings(**ON)
class NeverReady(_Before):
    """Its setup is still on its way."""

    def test_one_press_gets_it_ready(self):
        run = self.run_("run-1", "running")
        goal = WebsiteConnectionOperation.objects.create(connection=self.site, generation=1, idempotency_key="goal", action="prepare", state="pending")
        now = self.app.website()
        self.assertEqual((now["newPath"], now["state"], now["title"]), (True, "not_connected", "Let's get your website ready"))
        self.assertEqual((now["button"]["text"], now["button"]["does"], now["other"]["does"]), ("Get it ready", "try_again", "choose_repository"))
        self.assertEqual((now["website"]["repository"], now["website"]["address"], now["canStartOver"]), ("ada/site", "banksia.example", False))
        self.assertEqual((self.jobs(), run.status, on_new_path(self.site)), ([], "running", False), "looking changes nothing")

        self.assertEqual(self.app.say().status_code, 202)
        connection = self.begun()
        for each in (run, goal):
            each.refresh_from_db()
        self.assertEqual((connection.pk, connection.state, connection.generation, on_new_path(connection)), (self.site.pk, "connected", 2, True))
        self.assertEqual((run.status, goal.state), ("cancelled", "cancelled"), "two of us never work on one website")
        job = self.worker.claim("connect")
        self.assertEqual((job["website"]["repository"], job["website"]["address"], job["author"]["login"]), ("ada/site", "https://banksia.example", "ada"))
        self.app.say()
        self.assertEqual(len(self.jobs()), 1, "a second press is no second job")

    def test_our_staff_hears_of_no_incident_when_older_work_makes_way(self):
        def heard(each):
            each.refresh_from_db()
            for reason in ("run_terminal", "codeless_terminal"):
                founder_journey_alerts.queue_founder_journey_alert(organization=self.company.organization, alert_reason=reason, run=each)
            each.refresh_from_db()
            return sorted((each.result or {}).get(founder_journey_alerts.RECEIPTS_KEY, {}))

        failed, going = self.run_("run-1", "failed"), self.run_("run-2", "running")
        self.assertEqual(self.app.say().status_code, 202)
        self.begun()
        self.assertEqual((heard(failed), heard(going)), (["codeless_terminal", "run_terminal"], []))

    def test_home_speaks_of_no_setup_that_failed_the_older_way(self):
        """One press begins anew, so nothing of that is left for our team to fix."""
        def says():
            return founder_journey.project_founder_journey(self.company.organization, user=self.user, company=self.company)["headline"]

        self.run_("run-1", "failed")
        with override_settings(ARTICLES_FAILURE_POLICY_V2_ENABLED=True, ARTICLES_SELF_HEAL_LEGACY_ORGANIZATIONS=str(self.company.organization_id)):
            self.assertNotEqual(says(), "We're fixing this")
            WebsiteConnectionOperation.objects.create(connection=self.site, generation=1, idempotency_key="off", action="remove-articles", state="awaiting_merge")
            self.assertEqual(says(), "We're fixing this", "the older code still works on this one")

    def test_what_they_correct_with_the_first_press_counts(self):
        self.assertEqual(self.app.say(address="www.banksia.example/shop").status_code, 202)
        self.assertEqual(self.begun().site_url, "https://www.banksia.example/shop")

    def test_through_github_it_is_the_repository_they_had(self):
        self.github.repository("ada/banksia", 77)
        for state in ("connected", "paused", "revoked"):
            with self.subTest(state):
                WebsiteJob.objects.all().delete()
                WebsiteSetup.objects.all().delete()
                WebsiteConnection.objects.update(state=state)
                now = self.app.website()
                self.assertEqual((now["newPath"], now["title"] == "Let's get your website ready"), (True, state != "revoked"))
                self.assertEqual(self.app.connect(self.github), "connected")
                self.assertEqual((self.begun().pk, self.connection.state), (self.site.pk, "connected"))

    def test_they_choose_it_again_or_another_one(self):
        self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 202)
        self.assertEqual(self.begun().pk, self.site.pk)
        WebsiteJob.objects.all().delete()
        WebsiteSetup.objects.all().delete()
        self.github.repository("ada/second", 88)
        answer = self.app.choose(self.github, "ada/second")
        self.assertEqual(answer.status_code, 202, answer.content)
        self.assertEqual((self.begun().github_repo, WebsiteConnection.objects.get(pk=self.site.pk).state), ("ada/second", "disconnected"))

    def test_an_older_app_has_a_button_for_it_too(self):
        self.older_press("verify-access")               # One that such an app sends without a press.
        self.older_press("pause")
        self.assertEqual((self.connection.state, self.jobs()), ("paused", []), "only another go begins here")
        for state in ("paused", "connected"):
            for action in ("prepare", "reconnect"):
                with self.subTest(action, state=state):
                    WebsiteJob.objects.all().delete()
                    WebsiteSetup.objects.all().delete()
                    WebsiteConnection.objects.update(state=state)
                    self.assertLess(self.older_press(action).status_code, 300)
                    self.assertEqual(self.begun().state, "connected")

    def test_the_older_list_of_steps_and_new_articles_agree(self):
        def seen():
            config = OrganizationContentConfig.objects.get(organization=self.company.organization)
            said = founder_setup_state._articles_page_facts(self.company.organization, company=self.company, config=config, user=self.user, marker={},
                                                            connection=self.connection, setup_run=None)
            return said, writes_on_new_path(self.company.organization)

        self.assertEqual(seen(), ({"articlesPage": "not_started"}, True))
        self.app.say()
        self.assertEqual(seen(), ({"articlesPage": "working"}, True))

    def test_two_startups_with_one_repository(self):
        ben = founder("ben-codes")
        company = startup(ben, "wattle.example", "Wattle")
        theirs = self.older(ben, company)
        place = WebsiteConnectionTarget.objects.create(connection=theirs, target_key="articles", generation=1)
        answer = self.app.say()
        self.assertEqual((answer.status_code, self.jobs(), self.connection.generation), (409, [], 1), "ours is in it already, for the other one")
        place.delete()
        self.assertEqual(self.app.say().status_code, 202, "neither of them has anything of ours in it")
        self.begun()
        answer = App(ben, company).say()
        self.assertEqual((answer.status_code, WebsiteJob.objects.count()), (409, 1))
        self.assertIn("connected to another startup", answer.json()["detail"])
        self.assertEqual(WebsiteConnection.objects.get(organization=company.organization).generation, 1, "nothing of theirs has changed")

    def test_after_a_disconnect_the_older_way(self):
        transition_connection(OrganizationContentConfig.objects.get(), action="disconnect", expected=contract_for(self.site))
        self.assertEqual((self.app.website()["title"], self.app.website()["website"]), ("Connect your website", None))
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual(self.begun().pk, self.site.pk)

    def test_very_old_ones_that_only_have_a_name(self):
        ben = founder("ben-codes")
        self.older(ben, startup(ben, "wattle.example", "Wattle"), repository_id=None, github_repo="ben/shop")
        WebsiteConnection.objects.filter(pk=self.site.pk).update(repository_id=None)
        self.assertEqual(self.app.say().status_code, 202, "two that have no number are not the same one")
        self.begun()
        self.assertEqual(self.app.choose(self.github, "ada/site").status_code, 202)
        self.assertEqual((self.begun().pk, self.connection.repository_id), (self.site.pk, 42))


@override_settings(**ON)
class ThatWasReady(_Before):
    """It got a place for articles the older way. Two are on it, and every day MLAI looks for what to write next."""

    def setUp(self):
        super().setUp()
        WebsiteConnectionTarget.objects.create(connection=self.site, target_key="articles", generation=1, contract={"route_path": "/articles"})
        self.pitch, self.hire = self.wrote("live", number=11), self.wrote("merged", "How to hire", 12)
        OrganizationContentConfig.objects.update(daily_discovery_enabled=True, default_publish_target_id="articles")

    def found(self, *articles):
        """What a worker finds in the history of their code."""
        def row(kind, number, address, article_id=""):
            return change(kind, id=str(uuid.uuid5(self.site.pk, str(number))), article_id=article_id, article_version=f"pull-request-{number}" if article_id else "", state="live",
                          imported=True, landed={"at": "2026-12-01T00:00:00+00:00", "pull_request": number}, made={
                              "base_commit": "c0", "addresses": [address], "files": [{"path": f"content/{number}.md", "before": None, "after": {"sha": "s", "mode": "100644"}, "text": True}]})

        return [row("setup", 7, "/articles"), *(row("article", article.pr_number, article.canonical_path, str(article.pk)) for article in articles)]

    def test_one_press_and_what_they_had_stays(self):
        waits, works = self.run_("run-1", "approval_required", "confirmed_topic"), self.run_("run-2", "running", "direct_generate")
        now = self.app.website()
        self.assertEqual((now["newPath"], now["state"], now["title"], now["button"]["does"]), (True, "not_connected", "Let's get your website ready", "try_again"))
        self.assertEqual((self.jobs(), on_new_path(self.site)), ([], False), "looking changes nothing")
        self.assertEqual(self.app.say().status_code, 202)
        self.assertEqual((self.begun().pk, self.connection.generation), (self.site.pk, 2))
        for run in (waits, works):
            run.refresh_from_db()
        self.assertEqual((waits.status, works.status), ("approval_required", "cancelled"), "a draft that waits for them is nobody's work now")
        self.assertTrue(OrganizationContentConfig.objects.get().daily_discovery_enabled)
        self.assertEqual({article.publish_status for article in WrittenArticle.objects.all()}, {"live", "merged"})
        self.assertTrue(writes_on_new_path(self.company.organization))
        job = self.worker.claim("connect")
        known = job["request"]["look_back"]
        self.assertEqual((known["articles_at"], {each["title"] for each in known["articles"]}, known["pull_requests"]), ("/articles", {"How to pitch", "How to hire"}, [11, 12]))

    def test_until_a_worker_has_looked_nobody_says_that_nothing_of_ours_is_there(self):
        self.app.say()
        self.github.repository("ada/second", 88)
        for seen in range(2):
            now, chosen = self.app.leaving(), self.app.choose(self.github, "ada/second")
            self.assertEqual((now["now"]["title"], [way["does"] for way in now["ways"]], self.jobs()),
                             ("Finding what MLAI added to your website", ["disconnect_keep"], [("connect", "queued")]), "the job that connects it looks first")
            self.assertEqual((chosen.status_code, "Your articles are still in ada/site" in chosen.json()["detail"]), (409, True))
        job = self.worker.claim()
        self.worker.beat(job, step="Reading your code")
        self.assertEqual((self.app.leaving()["now"]["buttons"][0]["step"], self.app.website()["canStartOver"]), ("Reading your code", False))
        self.worker.beat(job, changes=self.found(self.pitch))
        self.assertEqual(self.app.leaving()["now"]["state"], "looking", "one that should be there is missing")
        self.worker.beat(job, changes=self.found(self.pitch, self.hire))
        now = self.app.leaving()
        self.assertEqual((now["now"], {way["does"]: way["pages"] for way in now["ways"]}), (None, {"remove_all": 3, "disconnect_keep": 0, "disconnect_take_out": 3}))
        self.assertEqual(self.app.choose(self.github, "ada/second").status_code, 409)
        self.assertEqual(self.connection.pk, self.site.pk)

    def test_when_it_is_ready(self):
        self.app.say()
        job = self.worker.claim()
        self.worker.finish(job, "done", changes=self.found(self.pitch, self.hire), setup={"facts": {**FOUND, "articles_at": "/articles"}, "method": {"format": "mlai-method-1"}},
                           result={"address": FOUND["address"], "articles_at": "/articles", "had_articles": True})
        now = self.app.website()
        self.assertEqual((now["state"], now["canStartOver"], now["found"]["articlesAt"]), ("ready", False, "banksia.example/articles"))
        self.assertEqual({way["does"]: way["pages"] for way in self.app.leaving()["ways"]}, {"remove_all": 3, "disconnect_keep": 0, "disconnect_take_out": 3},
                         "the articles that it had are ours, and so is the page that lists them")
        self.assertEqual(self.app.leaving(self.pitch)["article"]["words"], "1 page will stop working: this article. Everything else on your website stays as it is.")
        self.assertEqual(self.app.leave("remove_article", self.pitch).status_code, 202)
        job = self.worker.claim()
        self.assertEqual((job["kind"], "look_back" in job["request"]), ("remove", False), "it is on the list already")

    def test_what_they_asked_to_take_off_goes_first(self):
        self.app.leaving()
        self.worker.finish(self.worker.claim(), "done", changes=self.found(self.pitch, self.hire), result={"looked_at": "tip"})
        self.app.leave("remove_article", self.pitch)
        self.assertEqual(self.app.say().status_code, 202)
        self.assertEqual(self.jobs()[1:], [("remove", "queued"), ("connect", "queued")])
        first = self.worker.claim()
        self.assertEqual((first["kind"], "look_back" in first["request"], self.worker.claim()), ("remove", True, None))
        self.worker.finish(first, "done", result={"removed": [{"article_id": str(self.pitch.pk), "title": "How to pitch"}], "articles_page": "stays"}, changes=[change(
            "removal", article_id="", state="live", takes_out=[str(uuid.uuid5(self.site.pk, "11"))])])
        self.assertEqual({way["does"]: way["pages"] for way in self.app.leaving()["ways"]}, {"remove_all": 2, "disconnect_keep": 0, "disconnect_take_out": 2})
        self.assertEqual(self.worker.claim()["kind"], "connect")

    def test_who_is_leaving_leaves(self):
        self.app.leave("disconnect_keep")
        self.assertEqual(self.app.website()["title"], "Your website is being disconnected")
        for press in (lambda: self.app.say(), lambda: self.app.choose(self.github, "ada/site"), lambda: self.older_press("prepare")):
            answer = press()
            self.assertEqual((answer.status_code, answer.json()["detail"]), (409, "Your website is being disconnected. You can connect it again after that."))
        self.assertEqual((WebsiteJob.objects.exclude(state="cancelled").get().kind, on_new_path(self.site), self.connection.generation), ("disconnect", False, 1))

    def test_what_the_older_code_takes_off_ends_there(self):
        removal = WebsiteConnectionOperation.objects.create(connection=self.site, generation=1, idempotency_key="off", action="remove-articles", state="awaiting_merge")
        self.assertEqual(self.app.website(), {"newPath": False})
        way = self.app.http.post("/api/v1/my-startup/website/github", {"company_id": str(self.company.pk)}, format="json")
        with self.assertRaises(connecting.CantConnect) as again:
            connecting.linked_again(self.connection, self.user, branch="main")
        self.assertEqual([self.app.say().json()["detail"], self.app.choose(self.github, "ada/site").json()["detail"], way.json()["detail"], again.exception.words], [connecting.TAKING_OFF] * 4)
        self.older_press("prepare")
        self.assertEqual((self.jobs(), on_new_path(self.site), way.status_code), ([], False, 404))
        removal.delete()
        self.assertEqual(self.app.say().status_code, 202)

    def test_articles_that_went_to_another_website_of_theirs(self):
        """Nothing of ours is in the one they have now. So nobody has to look, and they may choose another one."""
        self.github.repository("ada/second", 88)
        WebsiteConnection.objects.filter(pk=self.site.pk).update(state="disconnected")
        kept = [{"id": str(article.pk), "repositoryId": "42"} for article in (self.pitch, self.hire)]
        WebsiteConnectionOperation.objects.create(connection=self.site, generation=1, idempotency_key="bind", action="disconnect", state="completed", payload={"retained_placements": kept})
        self.assertEqual(self.app.choose(self.github, "ada/second").status_code, 202)
        self.assertEqual((self.app.leaving()["now"], [way["words"] for way in self.app.leaving()["ways"]]),
                         (None, ["Nothing from MLAI is on your website, so nothing changes there."]))
        self.github.repository("ada/third", 99)
        self.assertEqual(self.app.choose(self.github, "ada/third").status_code, 202)
        self.assertEqual(self.connection.github_repo, "ada/third")

    def test_beside_an_article_that_can_not_go_there_yet(self):
        written = Written()
        article = written.write("How to sell")
        with patch.object(publishing, "_written", return_value=written):
            shown = self.app.see(article)
            self.assertEqual((shown["button"]["text"], shown["button"]["does"], shown["words"]),
                             ("Get it ready", "try_again", "Get your website ready first. It is one press, and nothing on it changes before you publish."))
            answer = self.app.press(article)
            self.assertEqual((answer.status_code, answer.json()["detail"]), (409, shown["words"]))
            self.app.say()
            self.assertEqual(self.app.see(article)["words"], "We are getting your website ready. You can publish as soon as that is done.")
