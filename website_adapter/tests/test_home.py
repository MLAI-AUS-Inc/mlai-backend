"""What the home of a startup says about its website, where there is one card for everything: alone, and beside an article."""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from content_factory.models import ArticlePublishStatus, OrganizationContentConfig, WrittenArticle
from content_factory.self_heal_testing import ALL_FLAGS_ON
from content_factory.website_models import WebsiteConnection
from founder_articles import publishing as written, store
from founder_articles.runs import MARK, READY
from founder_articles.tests.sample import article as document
from integrations.models import GitHubInstallation
from integrations.services import github_callback_reasons as github
from startup_updates.models import StartupProfile
from workflow_runs.models import ContentFactoryRun

from .. import queue, shown_home, trips
from ..models import WebsiteJob, WebsiteSetup
from .support import KEY, App, Worker, founder, later, startup, website

OURS = "Something went wrong on our side. Nothing is lost, and we are on it."
BOOTSTRAP = "/api/v1/my-startup/vibe-marketing/bootstrap/"
ACCESS = "Your GitHub connection doesn't work any more. Connect GitHub again and we carry on from here."
LEAVES = "Your website is being disconnected"
NEEDS_YOU = "Your website needs something from you, under Website."
GETTING_READY = "We are getting your website ready"
#: For each state its own card, and the sentence beside something else.
STATES = {
    "ready": (None, ""),
    "getting ready": ((GETTING_READY, "We find the right place for your articles and try it on a copy of your website. Most websites take up to half an hour, a large one "
                       "up to an hour and a half. Return to Website to check progress.", None),
                      f"{GETTING_READY}. Most take up to half an hour, a large one up to an hour and a half."),
    "takes longer": ((GETTING_READY, "This takes longer than usual. We keep trying. Return to Website to check progress.", None),
                     "Getting your website ready takes longer than usual. We keep trying."),
    "our trouble": (("We are on it", f"About your website: {OURS}", None), f"About your website: {OURS}"),
    "needs them": (("Your website needs you", "Nothing answers at your website's address. Check the address and try again.", "See what it needs"), NEEDS_YOU),
    "cannot": (("We can't add articles to this website",
                "Your articles live in another system and not in your website's code, so we can't add them for you. They are in Webflow.", "See what you can do"),
               "We can't add articles to your website right now. See why, and what you can do, under Website."),
    "no access": (("MLAI can't read your website on GitHub any more", ACCESS, "Give access on GitHub"), ACCESS),
    "disconnected": (("Your website isn't connected", "Your articles are safe here. Connect it, and you can publish.", "Connect your website"),
                     "Before you can publish, connect your website."),
    "from before": (("Let's get your website ready", "We get websites ready in a better way now, and find the right place for your articles. Nothing on your "
                     "website changes before you publish.", "Get it ready"), "Before you can publish, get your website ready. It is one press, under Website."),
    "leaves": ((LEAVES, "We'll tell you when it's done.", None), f"{LEAVES}."),
    "leaves, our trouble": ((LEAVES, OURS, None), f"{LEAVES}."),
    "leaves, needs them": ((LEAVES, "We can't open your website's code on GitHub any more, so we can't take anything out of it. Connect GitHub again and we carry on "
                            "from here.", "See what it needs"), NEEDS_YOU),
}
#: We are at work on it, and they can have an article written meanwhile.
MEANWHILE = ("getting ready", "takes longer", "our trouble")
#: Nobody has to do anything in these, so everybody in the team may read it.
BY_ITSELF = (*MEANWHILE, "leaves", "leaves, our trouble")


def card(now):
    return now["headline"], now["body"], (now["action"] or now["next"] or {}).get("label")


@override_settings(**ALL_FLAGS_ON, ROO_API_KEY=KEY, ARTICLES_FREE_FIRST_ARTICLE_ENABLED=True, COMMUNITY_CHAT_MEMBERSHIP_POLICY_VERSION="1")
class Home(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, self.worker = founder(), Worker()
        self.company = startup(self.user, "banksia.example")
        self.organization = self.company.organization
        self.app = App(self.user, self.company)
        StartupProfile.objects.create(organization=self.organization, short_description="Booking software for clinics.", target_audience="People who run a clinic")
        self.enterContext(patch("founder_articles.writer.finished_article", return_value=None))

    def website(self, state):
        """Their website, as it stands in one of the ``STATES``."""
        WebsiteConnection.objects.filter(organization=self.organization).delete()
        OrganizationContentConfig.objects.filter(organization=self.organization).delete()
        connecting = {"getting ready": [], "takes longer": [{"state": "again"}] * 2, "our trouble": [{"state": "needs_us", "problem": "our_machine"}],
                      "needs them": [{"state": "needs_founder", "problem": "no_public_site"}],
                      "cannot": [{"state": "done", "problem": "outside_system", "result": {"detail": "They are in Webflow."}}]}.get(state)
        with patch(f"{website.__module__}.startup", return_value=self.company):
            connection = website(self.user, ready=connecting is None, state={"no access": "revoked", "disconnected": "disconnected"}.get(state, "connected"))
        if connecting is not None:
            queue.ask(connection, WebsiteJob.CONNECT, user=self.user)
        if state == "from before":
            WebsiteSetup.objects.all().delete()
        if state.startswith("leaves"):
            queue.ask(connection, WebsiteJob.DISCONNECT, about=[queue.TAKE_OUT], user=self.user)
            connecting = {"leaves, our trouble": [{"state": "needs_us", "problem": "our_machine"}],
                          "leaves, needs them": [{"state": "needs_founder", "problem": "reconnect_github"}]}.get(state)
        for turn in connecting or ():
            later(hours=2)
            self.assertEqual(self.worker.finish(self.worker.claim(), **turn).status_code, 200)
        return connection

    def run_(self, status="completed", *, ended=timedelta(0), **result):
        run = ContentFactoryRun.objects.create(run_id=f"run-{ContentFactoryRun.objects.count()}", workflow="article_generation", domain=self.organization.domain,
                                               organization=self.organization, status=status, result=result,
                                               run_request={MARK: True, "topic": "street trees", "delivery_mode": "content_only"})
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - ended)
        return run

    def draft(self):
        return store.keep(self.run_(), document())

    def online_from_before(self):
        WrittenArticle.objects.create(organization=self.organization, title="Live", slug="live", category="guides", primary_keyword="live", publish_status=ArticlePublishStatus.LIVE,
                                      live_url="https://banksia.example/live", published_at=timezone.now(), live_verified_at=timezone.now())

    def unwritten(self, ended):
        """An article that couldn't be written, some time ago."""
        return self.run_("failed", ended=ended, article_terminal_refund={"status": "not_required", "settlement_reason": "not_written"})

    def home(self, **asked):
        answer = self.app.http.get("/api/v1/my-startup/journey", {"company_id": str(self.company.pk), **asked})
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()

    def assertAboutTheWebsite(self, now, state):
        """The apps lead from this card to the website's page. They refuse one that comes with an article it doesn't speak of."""
        self.assertEqual(card(now), STATES[state][0])
        self.assertEqual((now["stage"], now["state"], (now["action"] or {}).get("id"), now["next"]),
                         ("setup", "your_turn", "authorize_github", None) if STATES[state][0][2] else ("setup", "working", None, None))
        self.assertEqual((now["runId"], now["article"], now["failure"], now.get("pointsOutcome")), (None, None, None, None))

    # --- with nothing under way

    def test_a_website_that_waits_for_its_founder_has_the_card(self):
        """While we are at work on it, they are offered an article."""
        WrittenArticle.objects.create(organization=self.organization, title="From before", slug="from-before", category="guides", primary_keyword="before")
        for state, (_, beside) in STATES.items():
            with self.subTest(state):
                self.website(state)
                now = self.home()
                if state not in ("ready", *MEANWHILE):
                    self.assertAboutTheWebsite(now, state)
                else:
                    self.assertEqual((now["stage"], now["next"] and now["next"]["kind"] or now["action"]["id"]), ("first_article", "buy_points"))
                    self.assertEqual(now["body"], beside or None)

    def test_a_first_article_is_offered_while_a_website_gets_ready(self):
        self.website("getting ready")
        now = self.home()
        self.assertEqual((now["headline"], now["next"]["kind"]), ("Your first article is on us", "write_first_article"))
        self.assertTrue(now["body"].startswith(f"{STATES['getting ready'][1]} "), now["body"])

    def test_who_has_no_article_reads_what_their_website_s_page_says(self):
        self.website("disconnected")
        self.assertEqual(card(self.home()), ("Your website isn't connected", self.app.website()["words"], "Connect your website"))
        attempt = trips.start(self.organization, self.user, self.company.pk, "session", {}, deliberate=True)
        trips.ended(self.organization, github.NO_REPO, user=self.user, company_id=self.company.pk, attempt_id=attempt["attempt_id"])
        self.assertEqual(self.home()["body"], "We can't see your website's code on GitHub yet. Give MLAI access to it.")
        GitHubInstallation.objects.all().delete()           # They have never been there, and are on their way.
        trips.start(self.organization, self.user, self.company.pk, "session", {}, deliberate=True)
        self.assertEqual(self.home()["body"], "Finish on GitHub, and we carry on here.")

    def test_who_is_new_is_led_to_their_website_as_before(self):
        for gate, kind in ((True, "add_website"), (False, "write_first_article")):
            with self.subTest(gate=gate), override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=gate):
                now = self.home()
                self.assertEqual((now["next"]["kind"], "website" in now["body"]), (kind, gate))
        self.assertEqual(shown_home.read(self.organization, self.user, may=True, began=False), shown_home.OnHome())

    def test_an_article_from_before_that_is_online_has_the_card_only_while_the_website_is_ready(self):
        self.online_from_before()
        for state in STATES:
            with self.subTest(state):
                self.website(state)
                self.assertAboutTheWebsite(self.home(), state) if state != "ready" else self.assertEqual(card(self.home()), ("Your article is live!", None, "View article"))

    # --- beside an article

    def test_an_article_that_is_under_way_keeps_the_card(self):
        saved = self.draft()
        for state, (_, beside) in STATES.items():
            with self.subTest(state):
                self.website(state)
                now = self.home()
                self.assertEqual(card(now), ("Your draft is ready", " ".join(filter(None, (READY, beside))), "Read your article"))
                self.assertEqual((now["runId"], now["article"]["runId"]), (saved.run.run_id,) * 2)
        self.run_("running")
        now = self.home()
        self.assertEqual(now["headline"], "We're writing your article")
        self.assertTrue(now["body"].endswith(STATES["leaves, needs them"][1]), now["body"])

    def test_an_article_makes_way_for_the_website_once_it_is_online_or_known_not_to_come(self):
        """They have a day to read why there is none, and may try again while we are at work on the website."""
        for over, says, keeps in ((self.draft, "Your article is live!", ("ready",)), (lambda: self.unwritten(timedelta(hours=25)), "We couldn't write this one", MEANWHILE),
                                  (lambda: self.unwritten(timedelta(hours=23)), "We couldn't write this one", tuple(STATES))):
            over()
            for state, (_, beside) in STATES.items():
                with self.subTest(state, says=says, keeps=len(keeps)), patch("founder_articles.website.progress_of", return_value={"state": "live", "words": "", "link": "https://banksia.example/a"}):
                    self.website(state)
                    now = self.home()
                    if state in keeps:
                        self.assertEqual((now["headline"], now["runId"]), (says, now["article"]["runId"]))
                        self.assertTrue((now["body"] or "").endswith(beside), now["body"])
                    elif state == "ready":
                        self.assertEqual((now["stage"], now["runId"], now["article"], now["failure"], now.get("pointsOutcome")), ("first_article", None, None, None, None))
                    else:
                        self.assertAboutTheWebsite(now, state)

    def test_an_article_that_is_not_to_come_makes_way_for_one_that_is_online(self):
        """A ready website says nothing itself. Its founder reads the last good news then, unless their points aren't back yet."""
        self.website("ready")
        self.online_from_before()
        run = self.unwritten(timedelta(hours=23))
        self.assertEqual(self.home()["headline"], "We couldn't write this one")
        ContentFactoryRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(card(self.home()), ("Your article is live!", None, "View article"))
        ContentFactoryRun.objects.filter(pk=run.pk).update(
            run_request={**run.run_request, "roo_points_cost": 12}, result={"article_terminal_refund": {"status": "pending", "settlement_reason": "not_written"}})
        self.assertEqual(self.home()["headline"], "We couldn't write this one")

    def test_what_stops_both_is_said_once(self):
        """Its publish can't go on because we lost our access. That is on the article's card already."""
        connection, saved = self.website("ready"), self.draft()
        queue.ask(connection, WebsiteJob.PUBLISH, about=[queue.of_article(saved.pk, written.version(saved))], user=self.user)
        self.worker.finish(self.worker.claim(), "needs_founder", problem="reconnect_github")
        self.assertEqual(card(self.home()), ("Your article isn't online yet", ACCESS, "Open your article"))

    def test_the_page_of_one_article_is_about_that_article(self):
        run = self.draft().run
        self.website("needs them")
        self.assertEqual(self.home(runId=run.run_id)["body"], READY)
        run = self.unwritten(timedelta(days=9))
        for state in ("needs them", "ready"):
            with self.subTest(state):
                self.website(state)
                self.assertEqual(self.home(runId=run.run_id)["headline"], "We couldn't write this one")
                self.assertAboutTheWebsite(self.home(), state) if state != "ready" else self.assertEqual(self.home()["stage"], "first_article")

    # --- before an article is written

    def first(self):
        """What the apps show in place of every button that starts an article."""
        answer = self.app.http.get(BOOTSTRAP, {"company_id": str(self.company.pk), "view": "summary"})
        self.assertEqual(answer.status_code, 200, answer.content)
        first = answer.json()["articleCapabilities"]["websiteFirst"]
        return first and (first["words"], first["button"])

    @override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=True)
    def test_nobody_is_offered_an_article_before_a_website_is_connected(self):
        """A website that is being prepared counts, and so does one from before this app."""
        connect = ("Connect your website first, so that your article has a place to go.", "Connect your website")
        leaves = ("Your website is being disconnected. You can write again once a website is connected.", "See how it stands")
        first = {"disconnected": connect, "no access": (ACCESS, "Connect your website"), "cannot": (STATES["cannot"][1], "See what you can do"),
                 **dict.fromkeys(("leaves", "leaves, our trouble", "leaves, needs them"), leaves)}
        self.assertEqual(self.first(), connect, "never connected")
        for state in STATES:
            with self.subTest(state):
                self.website(state)
                self.assertEqual(self.first(), first.get(state))
        self.website("disconnected")
        with override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=False):
            self.assertIsNone(self.first())

    @override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=True)
    def test_who_waits_for_an_owner_at_github_hears_that_before_writing(self):
        self.website("disconnected")
        OrganizationContentConfig.objects.filter(organization=self.organization).update(website_connection=None, article_system={
            "github_owner_request": {"requested_at": timezone.now().isoformat(), "user_id": self.user.pk, "company_id": str(self.company.pk)}})
        self.assertEqual(self.first(), ("An owner of your GitHub organisation has to approve MLAI first. Then we write for your website.", "See how it stands"))

    @override_settings(ARTICLES_FIRST_ARTICLE_REQUIRES_CONNECTED_WEBSITE=True)
    def test_the_articles_page_is_there_when_nobody_can_say_who_may_write(self):
        self.website("disconnected")
        with patch.object(shown_home, "before_writing", side_effect=RuntimeError("unwell")), self.assertLogs("founder_articles.website", "ERROR"):
            self.assertIsNone(self.first())

    def order(self, **more):
        return self.app.http.post(f"/api/v1/my-startup/vibe-marketing/article/?company_id={self.company.pk}", {"topic": "Street trees", "clientRequestId": "press-1", **more},
                                  format="json")

    @override_settings(CONTENT_FACTORY_URL="https://factory.example", CONTENT_FACTORY_API_KEY="test-only")
    def test_no_article_is_ordered_before_a_website_is_connected_once_the_rule_is_on(self):
        """The owner's rule for every article, also one paid with points. What the apps say first and what a press hears are the same."""
        charged = self.enterContext(patch("content_factory.vibe_marketing_views._charge_roo_points_for_article", return_value=(self.user, None, {}, None)))
        self.enterContext(patch("content_factory.vibe_marketing_views._queue_content_factory_run", return_value=SimpleNamespace(run_id="new-run", status="queued")))
        self.enterContext(patch("content_factory.vibe_marketing_views._mark_keyword_in_progress"))
        self.assertIsNone(self.first())
        self.assertEqual(self.order(clientRequestId="press-0").status_code, 202, "the rule is off until its setting is on")
        with override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=True):
            refused = set()
            for number, state in enumerate((None, *STATES)):
                with self.subTest(state):
                    charged.reset_mock()
                    if state:
                        self.website(state)
                    first, answer = self.first(), self.order(clientRequestId=f"press-of-{number}")
                    if first:
                        refused.add(state)
                        self.assertEqual((answer.status_code, answer.json()["detail"], answer.json()["reason"]), (409, first[0], "website_not_connected"))
                        self.assertEqual(answer.json()["articleError"]["failure"]["copy"]["headline"], "Your website comes first")
                    else:
                        self.assertEqual(answer.status_code, 202, answer.content)
                    self.assertEqual(charged.called, not first)
            self.assertEqual(refused, {None, "disconnected", "no access", "cannot", "leaves", "leaves, our trouble", "leaves, needs them"})
            self.website("disconnected")
            self.assertEqual(self.order().status_code, 409)
            WebsiteConnection.objects.update(state="connected")
            self.assertEqual(self.order().status_code, 202, "the same press again, once it is connected")

    def test_who_can_t_write_another_article_is_led_to_the_website_in_place_of_another_try(self):
        """An article couldn't be written, and then the rule keeps the next one waiting for a website."""
        self.unwritten(timedelta(hours=1))
        with override_settings(ARTICLES_REQUIRE_CONNECTED_WEBSITE=True):
            for state in STATES:
                with self.subTest(state):
                    self.website(state)
                    first, now = self.first(), self.home()
                    self.assertEqual(now["headline"], "We couldn't write this one")
                    self.assertTrue(now["body"].startswith("Something went wrong on our side. No charge."), now["body"])
                    if first:
                        self.assertTrue(now["body"].endswith(first[0]), now["body"])
                        self.assertEqual((now["stage"], now["state"], now["action"]["id"], now["action"]["label"]), ("setup", "your_turn", "authorize_github", first[1]))
                        self.assertEqual((now["next"], now["runId"], now["article"], now["failure"], now.get("pointsOutcome")), (None,) * 5)
                    else:
                        self.assertEqual((now["next"]["label"], now["runId"]), ("Try again", now["article"]["runId"]))

    # --- who, and when

    def test_somebody_of_the_team_only_hears_what_goes_on_by_itself(self):
        mate = founder("bo")
        team = {"startup_team": {"version": 1, "owner_user_id": self.user.pk, "frozen": False, "requests": [], "invite": None, "history": [],
                                 "members": [{"user_id": mate.pk, "state": "active", "rights": {"write_articles": True}}]}}
        self.draft()
        self.app = App(mate, self.company)
        for state, (_, beside) in STATES.items():
            with self.subTest(state):
                self.website(state)
                OrganizationContentConfig.objects.filter(organization=self.organization).update(pillar_strategy=team)
                now = self.home()
                self.assertEqual((now["viewerRole"], now["body"]), ("member", f"{READY} {beside}" if state in BY_ITSELF else READY))
        ContentFactoryRun.objects.all().delete()
        for state in STATES:
            with self.subTest("nothing under way", state=state):
                self.website(state)
                OrganizationContentConfig.objects.filter(organization=self.organization).update(pillar_strategy=team)
                now = self.home()
                # Our access is asked for as before. The apps say there that this is for the owner.
                self.assertEqual(now["stage"], "setup" if state == "no access" else "first_article")
                self.assertNotIn(ACCESS, now["body"] or "")
        self.online_from_before()
        self.website("getting ready")
        OrganizationContentConfig.objects.filter(organization=self.organization).update(pillar_strategy=team)
        self.assertEqual(card(self.home()), ("Your article is live!", STATES["getting ready"][1], "View article"))

    def test_who_waits_for_an_owner_at_github_gets_the_link_for_them(self):
        connection = self.website("disconnected")
        OrganizationContentConfig.objects.filter(organization=self.organization).update(website_connection=None, article_system={
            "github_owner_request": {"requested_at": timezone.now().isoformat(), "user_id": self.user.pk, "company_id": str(self.company.pk)}})
        self.assertEqual(self.home()["action"]["label"], "Copy the link for your owner")
        self.draft()
        self.assertEqual(self.home()["body"], f"{READY} Before you can publish, an owner of your GitHub organisation has to approve MLAI.")
        self.assertEqual(WebsiteConnection.objects.get().pk, connection.pk)

    def test_home_asks_every_few_seconds_and_starts_nothing(self):
        self.website("needs them")
        WebsiteJob.objects.update(problem="site_does_not_build", not_before=timezone.now() + timedelta(days=1), updated_at=timezone.now() - timedelta(minutes=5))
        before = WebsiteJob.objects.values().get()
        self.assertEqual(self.home()["headline"], "Your website needs you")
        self.assertEqual(WebsiteJob.objects.values().get(), before)
        self.app.website()
        self.assertNotEqual(WebsiteJob.objects.values().get(), before, "on the website's own page it is looked at once")

    def test_home_is_there_when_nobody_can_say_how_the_website_is(self):
        self.website("needs them")
        with patch.object(shown_home, "read", side_effect=RuntimeError("unwell")), self.assertLogs("content_factory.founder_journey", "ERROR"):
            self.assertEqual(self.home()["headline"], "Your first article is on us")
