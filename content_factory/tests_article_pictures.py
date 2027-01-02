"""How article pictures look: from the founder's website, as it always was, or as they want it."""
from base64 import b64encode
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from content_factory import article_pictures, founder_improvements
from content_factory.editorial_catalog import public_strategy
from content_factory.models import OrganizationContentConfig
from founder_articles.models import Article
from founder_articles.writer import Answer
from organizations.models import Organization
from website_adapter.models import WebsiteJob, WebsiteSetup
from website_adapter.tests.support import KEY, Worker, founder, website
from website_adapter.tests.test_own_pictures import PLAN

URL = "/api/v1/vibe-marketing/article-pictures/"
DRAWN = {**PLAN, "in_short": "flat drawings in orange and teal."}


def picture(size=(1200, 800), kind="PNG", mode="RGBA"):
    from PIL import Image

    data = BytesIO()
    Image.new(mode, size, "orange").save(data, format=kind)
    return f"data:image/{kind.lower()};base64,{b64encode(data.getvalue()).decode()}"


@override_settings(ARTICLES_OWN_PICTURES_ORGANIZATIONS=frozenset({"automatic"}), ROO_API_KEY=KEY)
class ArticlePictures(TestCase):
    def setUp(self):
        self.founder = founder()
        self.website = website(self.founder)
        self.organization = self.website.organization
        self.app = APIClient()
        self.app.force_authenticate(self.founder)
        self.asked, self.answers, self.starts = [], {}, Answer(202, {})
        for name, fake in (("ask", self.ask), ("result", lambda job: self.answers.get(job, Answer(200, {"status": "working"})))):
            fake = patch(f"founder_articles.writer.{name}", fake)
            fake.start()
            self.addCleanup(fake.stop)

    def ask(self, request):
        self.asked.append(request)
        return self.starts

    def found(self, **found):
        WebsiteSetup.objects.filter(connection=self.website).update(
            facts={"host": "vercel", "pictures": {"again": (timezone.now() + timedelta(days=9)).isoformat(), **found}})

    def done(self, plan=DRAWN, number=-1):
        self.answers[self.asked[number]["job"]] = Answer(200, {"status": "done", "result": {
            "plan": plan, "picture": {"url": "https://pictures.test/one.png", "alt": "A dog"}}})

    def see(self):
        return self.app.get(URL).json()

    def say(self, status=200, **said):
        answer = self.app.post(URL, {"press": "press-0001", **said}, format="json")
        self.assertEqual(answer.status_code, status, answer.content)
        return answer.json()

    def test_a_style_on_their_website_counts_without_a_press(self):
        self.found(found="style", plan=PLAN, looked_at=22, shown=["website-adapter/a/b/own-1.jpg"])
        with patch("website_adapter.files.to_open", lambda address: f"https://open.test/{address}"):
            seen = self.see()
        self.assertEqual(seen["words"], "We looked at 22 pictures on your website. New article pictures will be bright photos of dogs.")
        self.assertEqual((seen["chosen"], seen["learnedFrom"]), ("website", ["https://open.test/website-adapter/a/b/own-1.jpg"]))
        self.assertEqual(article_pictures.for_writer(self.organization), {"plan": PLAN, "earlier": []})

    def test_without_one_the_standard_look_stays(self):
        for found, words in (("too_few", "too few pictures"), ("too_different", "all look different"), ("not_seen", "try again tomorrow")):
            with self.subTest(found):
                self.found(found=found)
                seen = self.see()
                self.assertIn(words, seen["words"])
                self.assertTrue(seen["words"].endswith("New article pictures will be candid photos of everyday moments."))
                self.assertEqual((seen["chosen"], seen["choices"][0]["possible"], seen["canMakeExample"]), ("standard", False, False))
                self.assertIsNone(article_pictures.for_writer(self.organization)["plan"])
                self.assertEqual(self.app.put(URL, {"choice": "website"}, format="json").status_code, 409)

    def test_opening_the_screen_has_their_pictures_looked_at(self):
        self.assertTrue(self.see()["looking"])
        self.assertEqual(WebsiteJob.objects.get().about, ["pictures"])

    def test_a_website_that_was_just_connected_is_looked_at(self):
        WebsiteJob.objects.create(connection=self.website, kind="connect")
        worker = Worker()
        with self.captureOnCommitCallbacks(execute=True):
            worker.finish(worker.claim(), "done")
        self.assertEqual(WebsiteJob.objects.exclude(kind="connect").get().about, ["pictures"])

    def test_the_standard_look_by_hand_wins_over_their_website(self):
        self.found(found="style", plan=PLAN)
        seen = self.app.put(URL, {"choice": "standard"}, format="json").json()
        self.assertEqual((seen["chosen"], seen["words"]), ("standard", "New article pictures will be candid photos of everyday moments."))
        self.assertIsNone(article_pictures.for_writer(self.organization)["plan"])
        self.assertEqual(self.app.put(URL, {"choice": "website"}, format="json").json()["chosen"], "website")
        self.assertEqual(self.app.put(URL, {"choice": "own"}, format="json").status_code, 409)

    def test_a_look_of_their_own_counts_once_it_is_made_and_survives_another_website(self):
        self.found(found="style", plan=PLAN)
        seen = self.say(words="Flat drawings,  in our colours", pictures=[picture(), picture(kind="JPEG", mode="RGB")])
        self.assertEqual((seen["chosen"], seen["making"]), ("website", "Making your new look…"))
        request = self.asked[0]
        self.assertEqual((request["kind"], request["words"], request["now"]), ("look", "Flat drawings, in our colours", PLAN))
        self.assertTrue(len(request["likes"]) == 2 and all(each.startswith("/9j/") and len(each) < 400_000 for each in request["likes"]))
        self.say(words="Flat drawings", pictures=[])
        self.assertEqual(len(self.asked), 1, "the same press starts it once")
        self.done()
        self.assertEqual(article_pictures.for_writer(self.organization)["plan"], DRAWN, "also when nobody came back to look")
        seen = self.see()
        self.assertEqual((seen["chosen"], seen["ownWords"], seen["making"]), ("own", "Flat drawings, in our colours", ""))
        self.assertEqual((seen["words"], seen["example"]), ("New article pictures will be flat drawings in orange and teal.",
                                                            {"url": "https://pictures.test/one.png", "alt": "A dog"}))
        WebsiteSetup.objects.update(facts={})
        self.assertEqual(self.see()["chosen"], "own")

    def test_what_could_not_be_made_leaves_everything_as_it_was(self):
        self.say(words="Something")
        self.answers[self.asked[0]["job"]] = Answer(200, {"status": "failed", "reason": "Try other words."})
        seen = self.see()
        self.assertEqual((seen["failed"], seen["making"], seen["chosen"]), ("Try other words.", "", "standard"))
        self.starts = Answer(422, {})
        self.assertEqual(self.say(409, press="press-0002", words="More")["detail"], article_pictures.SORRY)
        self.starts = Answer(0, {})
        self.say(press="press-0003", words="More")
        self.assertEqual([each["job"] for each in self.asked[-2:]], [self.asked[-1]["job"]] * 2)
        self.answers[self.asked[-1]["job"]] = Answer(404, {})
        self.assertEqual(self.see()["failed"], article_pictures.SORRY)

    def test_one_example_is_made_of_each_look(self):
        self.say(409, example=True)
        self.found(found="style", plan=PLAN)
        self.assertTrue(self.see()["canMakeExample"])
        self.say(example=True)
        self.assertEqual(self.asked[0]["plan"], PLAN)
        self.done(plan=PLAN)
        seen = self.see()
        self.assertEqual((seen["chosen"], seen["example"]["alt"], seen["canMakeExample"]), ("website", "A dog", False))
        self.found(found="style", plan=DRAWN)
        self.assertIsNone(self.see()["example"], "it was of another look")

    def test_what_they_send_is_checked(self):
        for said in ({}, {"words": "x" * 601}, {"pictures": ["data:image/png;base64,aGVsbG8="]}, {"pictures": [picture((9, 9))] * 7},
                     {"words": "x", "press": "no"}, {"pictures": "x"}):
            with self.subTest(str(said)[:40]):
                self.say(400, **said)
        self.assertEqual(self.asked, [])
        with patch.object(article_pictures, "A_DAY", 1):
            self.say(words="One")
            self.say(409, press="press-0002", words="Two")
            self.done()
            self.see()
            self.say(409, press="press-0003", words="Three")

    def test_the_writer_hears_what_the_last_main_pictures_showed(self):
        for number in range(12):
            Article.objects.create(organization=self.organization, document={"main_picture": "a", "pictures": {
                "a": {"asked": f"Scene {number}" if number % 2 else "", "alt": f"Seen {number}"}}})
        earlier = article_pictures.for_writer(self.organization)["earlier"]
        self.assertEqual((len(earlier), earlier[:2]), (10, ["Scene 11", "Seen 10"]))

    def test_only_who_may_edit_changes_it_and_only_in_the_rollout(self):
        with patch("content_factory.founder_improvements.may_edit", return_value=False):
            self.assertFalse(self.see()["canEdit"])
            self.say(403, words="Mine")
            self.assertEqual(self.app.put(URL, {"choice": "standard"}, format="json").status_code, 403)
        with override_settings(ARTICLES_OWN_PICTURES_ORGANIZATIONS=frozenset({"0"})):
            self.assertEqual(self.app.get(URL).status_code, 404)
            self.assertIsNone(article_pictures.for_writer(self.organization))
        with override_settings(ARTICLES_OWN_PICTURES_ORGANIZATIONS=frozenset({str(self.organization.pk)})):
            self.assertEqual(self.app.get(URL).status_code, 200)
            self.assertFalse(article_pictures.on(Organization.objects.create(name="Other", domain="other.example")))

    def test_it_travels_in_its_own_field_and_counts_as_a_step(self):
        self.app.put(URL, {"choice": "standard"}, format="json")
        config = OrganizationContentConfig.objects.get(organization=self.organization)
        self.assertNotIn(article_pictures.KEY, public_strategy(config.pillar_strategy))
        self.assertIn("pictures", founder_improvements._current_steps(config))
        answer = APIClient().get("/api/content-factory/org/config/", {"domain": self.organization.domain}, HTTP_X_API_KEY=KEY)
        self.assertEqual(answer.json()["article_pictures"], {"plan": None, "earlier": []})

    def test_it_opens_for_the_accounts_of_mlai_chat_too(self):
        self.assertEqual(resolve("/api/v1/my-startup/vibe-marketing/article-pictures/").func.view_class.__name__, "MyStartupArticlePicturesView")

    def test_nobodys_article_waits_for_it(self):
        with patch.object(article_pictures, "earlier", side_effect=RuntimeError):
            self.assertIsNone(article_pictures.for_writer(self.organization))
