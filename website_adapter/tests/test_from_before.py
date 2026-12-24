"""Founders who connected a website before there was this app, and whose setup never got ready. They begin here with one press."""
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.test import override_settings

from content_factory import founder_journey_alerts, founder_setup_state
from content_factory.models import OrganizationContentConfig, WrittenArticle
from content_factory.website_connections import contract_for, transition_connection
from content_factory.website_models import WebsiteConnection, WebsiteConnectionOperation, WebsiteConnectionTarget
from founder_articles.website import writes_on_new_path
from integrations.models import GitHubInstallation
from workflow_runs.models import ContentFactoryRun

from .. import INVITED, connecting, new_path_open, on_new_path
from ..models import WebsiteJob, WebsiteSetup
from .support import App, GitHub, founder, startup, website
from .test_connecting import ON, _Founder

ACTIONS = "/api/v1/my-startup/vibe-marketing/website-connection"


@override_settings(**ON)
class FromBefore(_Founder):
    """Ada connected ada/site in the spring, and its setup is still on its way."""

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

    def wrote(self, status):
        return WrittenArticle.objects.create(organization=self.company.organization, title="How to pitch", slug="how-to-pitch", category="guides", primary_keyword="pitch",
                                             publish_status=status)

    def begun(self):
        """The one job that a founder's press asks for."""
        self.assertEqual((self.jobs(), self.app.website()["state"]), ([("connect", "queued")], "getting_ready"))
        return self.connection

    def test_one_press_gets_it_ready(self):
        run = ContentFactoryRun.objects.create(run_id="run-1", organization=self.company.organization, workflow="article_system_setup", status="running", github_repo="ada/site",
                                               run_request={"website_connection_id": str(self.site.pk), "connection_generation": 1})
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
        def run(name, status):
            return ContentFactoryRun.objects.create(run_id=name, organization=self.company.organization, workflow="article_system_setup", status=status, github_repo="ada/site",
                                                    run_request={"website_connection_id": str(self.site.pk), "connection_generation": 1})

        def heard(each):
            each.refresh_from_db()
            for reason in ("run_terminal", "codeless_terminal"):
                founder_journey_alerts.queue_founder_journey_alert(organization=self.company.organization, alert_reason=reason, run=each)
            each.refresh_from_db()
            return sorted((each.result or {}).get(founder_journey_alerts.RECEIPTS_KEY, {}))

        failed, going = run("run-1", "failed"), run("run-2", "running")
        self.assertEqual(self.app.say().status_code, 202)
        self.begun()
        self.assertEqual((heard(failed), heard(going)), (["codeless_terminal", "run_terminal"], []))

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
                self.assertEqual((now["newPath"], now["title"] == "Let's get your website ready"), (True, state == "connected"))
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
        def press(action):
            with self.github:
                return self.app.http.post(f"{ACTIONS}/{action}", {"company_id": str(self.company.pk), "website_connection_id": str(self.site.pk),
                                                                  "connection_generation": self.connection.generation}, format="json")

        press("pause")
        self.assertEqual((self.connection.state, self.jobs()), ("paused", []), "only another go begins here")
        WebsiteConnection.objects.update(state="connected")
        self.assertLess(press("prepare").status_code, 300)
        self.begun()

    def test_the_older_list_of_steps_and_new_articles_agree(self):
        def seen():
            config = OrganizationContentConfig.objects.get(organization=self.company.organization)
            said = founder_setup_state._articles_page_facts(self.company.organization, company=self.company, config=config, user=self.user, marker={},
                                                            connection=self.connection, setup_run=None)
            return said, writes_on_new_path(self.company.organization, self.user)

        self.assertEqual(seen(), ({"articlesPage": "not_started"}, True))
        self.app.say()
        self.assertEqual(seen(), ({"articlesPage": "working"}, True))

    def test_one_that_got_further_stays_where_it_is(self):
        def stays():
            return self.app.website() == {"newPath": False} and self.app.say().status_code == 409 and not writes_on_new_path(self.company.organization, self.user)

        with override_settings(WEBSITE_ADAPTER_NEW_CONNECTIONS="off"):
            self.assertTrue(stays())
        for what, further in (("a place for articles", lambda: WebsiteConnectionTarget.objects.create(connection=self.site, target_key="articles", generation=1)),
                              ("an article on it", lambda: self.wrote("live")), ("one that was merged", lambda: self.wrote("merged")),
                              ("a removal", lambda: WebsiteConnectionOperation.objects.create(connection=self.site, generation=1, idempotency_key="off", action="remove-articles",
                                                                                            state="awaiting_merge")),
                              ("a founder who leaves", lambda: WebsiteJob.objects.create(connection=self.site, kind=WebsiteJob.DISCONNECT))):
            with self.subTest(what):
                made = further()
                self.assertTrue(stays())
                made.delete()
                self.assertTrue(self.app.website()["newPath"])
        self.wrote("written")
        self.assertTrue(self.app.website()["newPath"], "a draft is on nobody's website")

    def test_two_startups_with_one_repository(self):
        ben = founder("ben-codes")
        company = startup(ben, "wattle.example", "Wattle")
        self.older(ben, company)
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


@override_settings(**{**ON, "WEBSITE_ADAPTER_NEW_CONNECTIONS": "staff"})
class WhileItIsOpenToStaff(_Founder):
    """A few founders come first, and our staff says which."""

    def invite(self):
        self.user.groups.add(Group.objects.get_or_create(name=INVITED)[0])

    def test_founders_come_when_they_are_invited(self):
        self.user.groups.add(Group.objects.create(name="Volunteers"))
        self.assertEqual(self.app.website(), {"newPath": False})
        self.invite()
        self.assertEqual(self.app.website()["title"], "Connect your website")
        self.connected()
        self.user.groups.clear()
        self.assertEqual(self.app.website()["state"], "getting_ready", "what has begun goes on")

    def test_our_staff_lets_founders_in_from_the_list_of_users(self):
        self.client.force_login(founder("olive", is_staff=True, is_superuser=True))

        def choose(action):
            return self.client.post("/admin/core/user/", {"action": action, "_selected_action": [str(self.user.pk)]}, follow=True)

        with patch("integrations.services.slack_member_membership_epoch.invalidate_memberships_locked") as slack_rooms_ended:
            self.assertContains(choose("let_in_to_new_website_path"), "Let in: 1.")
            self.assertEqual(self.app.website()["title"], "Connect your website")
            self.assertContains(choose("take_out_of_new_website_path"), "No longer let in: 1.")
            self.assertEqual(self.app.website(), {"newPath": False})
        slack_rooms_ended.assert_not_called()

    def test_who_is_who(self):
        self.assertEqual([new_path_open(each) for each in (self.user, None, founder(is_staff=True))], [False, False, True])
        self.invite()
        self.assertTrue(new_path_open(self.user))
        for who, open_ in (("off", False), ("on", True)):
            with override_settings(WEBSITE_ADAPTER_NEW_CONNECTIONS=who):
                self.assertEqual((new_path_open(self.user), new_path_open(None)), (open_, open_), who)

    def test_a_website_that_is_ready_the_older_way_stays_there(self):
        connection = website(self.user)
        WebsiteSetup.objects.all().delete()
        WebsiteConnectionTarget.objects.create(connection=connection, target_key="articles", generation=1)
        self.invite()
        with self.assertRaises(connecting.CantConnect):
            connecting.press(connection, self.user)
