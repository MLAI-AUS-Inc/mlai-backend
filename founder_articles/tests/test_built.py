"""An article on the founder's own website, as that was really built: what they read of it, and who can open it.

The other half is content-factory's, which builds the website and saves the pages (decision 2026-12-24-built-pages)."""
import base64
from contextlib import ExitStack
import gzip
import json
import re
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from google.api_core.exceptions import NotFound
from rest_framework.test import APIClient

from content_factory.models import OrganizationContentConfig
from founder_articles import built, store
from founder_articles.models import Article
from founder_articles.publishing import version
from founder_articles.tests.sample import article
from founder_tools.models import VibeRaisingCompany
from website_adapter import queue
from website_adapter.models import WebsiteChange, WebsiteJob
from website_adapter.tests.support import KEY, App, Worker, change, founder, website

PAGE = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width"><meta http-equiv="refresh" content="0;url=https://elsewhere.example"><style>h1{color:teal}</style></head>'
        '<body><h1>%s</h1><a href="/blog/">Blog</a> <a href="/prices">Prices</a><script>steal()</script></body></html>')


class Storage:
    """Our private storage, in memory."""

    def __init__(self):
        self.files, self.away = {}, False

    def blob(self, address):
        def keep(data, content_type):
            self.files[address] = data, content_type

        def read():
            if self.away:
                raise OSError("away")
            if address not in self.files:
                raise NotFound(address)
            return self.files[address][0]
        return SimpleNamespace(upload_from_string=keep, download_as_bytes=read, generate_signed_url=lambda **_: f"https://signed.test/{address}")


class VersionEvidence(SimpleTestCase):
    def test_copy_and_preview_identify_the_saved_and_rendered_versions(self):
        from founder_articles.views import ArticleBuiltView, ArticleCopyView

        saved = SimpleNamespace(pk=uuid4(), number=2, updated_at=None, organization=object(), document=article())
        request = SimpleNamespace(user=object(), data={})
        copy, preview = ArticleCopyView(), ArticleBuiltView()
        preview.request, preview.company = request, SimpleNamespace(pk=1)
        with mock.patch.object(copy, "article", return_value=saved):
            response = copy.get(request, saved.pk)
        current = version(saved)
        self.assertEqual(response.data["version"], current)
        self.assertIn(saved.document["title"], response.data["text"])
        with mock.patch.object(preview, "article", return_value=saved), mock.patch.object(built.website, "start_check") as start:
            for stale in ("older", None, "", []):
                request.data = {"version": stale}
                self.assertEqual(preview.post(request, saved.pk).status_code, 409)
            start.assert_not_called()
            request.data = {"version": current}
            with mock.patch.object(built.website, "tried", return_value={"version": "older"}), \
                    mock.patch.object(built, "links", return_value=[{"name": "article"}]):
                result = preview.post(request, saved.pk).data
                self.assertEqual((result["version"], result["builtVersion"], result["newest"]), (current, "older", False))
                self.assertEqual(start.call_args.args[1]["version"], current)
            with mock.patch.object(built.website, "tried", return_value={"version": current}):
                empty = preview.get(request, saved.pk).data
                self.assertEqual((empty["builtVersion"], empty["newest"]), ("", False))
            start.assert_called_once()


@override_settings(ROO_API_KEY=KEY)
class Built(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.storage, self.user, self.worker = Storage(), founder(), Worker()
        patched = ExitStack()
        self.addCleanup(patched.close)
        patched.enter_context(mock.patch("core.firebase_utils.get_storage_bucket", return_value=self.storage))
        self.website = website(self.user, site_url="https://ada.example/shop/")
        self.organization = self.website.organization
        self.company = VibeRaisingCompany.objects.get(organization=self.organization)
        self.website.website_setup.facts.update(articles_at="/blog")
        self.website.website_setup.save()
        self.app = App(self.user, self.company)
        self.article = Article.objects.create(organization=self.organization, document=article())

    def url(self, article=None):
        return f"/api/v1/my-startup/articles/{(article or self.article).pk}/built?company_id={self.company.pk}"

    def see(self):
        answer = self.app.http.get(self.url())
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()

    def press(self):
        answer = self.app.http.post(self.url())
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()

    def kept(self, job, name, words):
        page = base64.b64encode(gzip.compress((PAGE % words).encode())).decode()
        return self.worker.post(f"{job['id']}/files/", name=name, page=page).json()["address"]

    def built(self, words="Street trees", pages=("/blog/trees", "/blog")):
        """A worker takes the check, builds the website and keeps these pages of it."""
        job = self.worker.claim()
        about, = job["request"]["articles"]
        rows = [{"page": page, "width": width, "address": self.kept(job, f"page-{number}-{width}", f"{words} {page} {width}")}
                for number, page in enumerate(pages) for width in ("computer", "phone")]
        self.worker.finish(job, "done", changes=[change(article_id=about["article_id"], article_version=about["version"], made={"addresses": ["/blog/trees/"], "files": []}, contents="",
                                                        check={"passed": True, "at": "2026-12-24T01:00:00+00:00", "pages": rows})])

    def opened(self, address):
        return APIClient().get(address)

    def test_an_article_and_the_articles_page_can_be_opened_before_visitors_see_them(self):
        now = self.press()
        self.assertEqual((now["state"], now["words"], now["pages"], now["builtAt"], now["pollAfterMs"]), ("building", built.BUILDING, [], None, 4000))
        self.assertEqual((self.press()["state"], WebsiteJob.objects.count()), ("building", 1), "it is on its way")
        self.built()
        now = self.see()
        self.assertEqual((now["state"], now["words"], now["newest"], now["builtAt"], now["pollAfterMs"]), ("ready", built.YOURS, True, "2026-12-24T01:00:00+00:00", 0))
        self.assertEqual([(page["name"], page["text"], page["place"]) for page in now["pages"]],
                         [("article", "Your article", "/blog/trees"), ("articles", "Your articles page", "/blog")])
        self.assertEqual(self.see(), now, "an open screen asks again, and the page it shows stays where it is")
        self.press()
        self.assertEqual(WebsiteJob.objects.count(), 1, "nothing new is to be built")

        page = self.opened(now["pages"][0]["phone"])
        html = page.content.decode()
        self.assertEqual(page.status_code, 200)
        self.assertIn("<h1>Street trees /blog/trees phone</h1>", html)
        wide = self.opened(now["pages"][1]["computer"]).content.decode()
        self.assertIn("computer</h1>", wide)
        self.assertEqual([re.findall('name="viewport" content="([^"]*)"', each) for each in (html, wide)], [["width=device-width"], ["width=1280"]])
        self.assertNotIn("steal()", html)
        self.assertNotIn("http-equiv", html)
        nonce = re.search("script-src 'nonce-([^']+)'", page["Content-Security-Policy"])[1]
        self.assertEqual(html.count("<script"), html.count(f'nonce="{nonce}"'))
        self.assertIn("sandbox allow-scripts", page["Content-Security-Policy"])
        self.assertEqual((page["Cache-Control"], page["X-Robots-Tag"]), ("private, no-store, no-transform", "noindex"))
        self.assertNotIn("X-Frame-Options", page)
        start = json.loads(re.search(r'id="mlai-start"[^>]*>(.*?)</script>', html)[1])
        self.assertEqual(start, {"home": "https://ada.example/shop", "places": ["/blog/trees", "/blog"]})
        self.assertEqual({kind for _, kind in self.storage.files.values()}, {"application/gzip"}, "our storage itself never shows it as a page")

    def test_a_change_is_built_when_somebody_looks_and_the_page_from_before_stays_meanwhile(self):
        self.press()
        self.built()
        store.edit(self.article.pk, [{"do": "words", "part": "intro", "at": "text", "html": "Councils plant fewer now."}], number=0, press=uuid4().hex, user=self.user)
        now = self.see()
        self.assertEqual((now["state"], now["words"], now["newest"]), ("ready", built.BEFORE, False))
        now = self.press()
        self.assertEqual((now["state"], now["words"], len(now["pages"])), ("building", built.AGAIN, 2))
        self.built("Three street trees")
        now = self.see()
        self.assertEqual((now["words"], now["newest"]), (built.YOURS, True))
        self.assertIn("Three street trees", self.opened(now["pages"][0]["computer"]).content.decode())

    def test_after_publish_the_preview_is_still_the_newest(self):
        self.press()
        self.built()
        name = queue.of_article(self.article.pk, version(self.article))
        job = queue.ask(self.website, WebsiteJob.PUBLISH, about=[name], user=self.user)
        now = self.see()
        self.assertEqual((now["state"], now["words"], now["newest"], len(now["pages"]), now["pollAfterMs"]), ("building", built.GOING_LIVE, True, 2, 4000))
        self.worker.finish(self.worker.claim(), "needs_founder", problem="press_publish_at_host", link="https://host.example/ada")
        self.assertEqual((self.see()["state"], self.see()["words"]), ("waiting", built.NOT_YET), "what they have to do stands beside Publish")
        WebsiteJob.objects.filter(pk=job.pk).update(state="done", problem="")
        WebsiteChange.objects.update(state="live")
        self.assertEqual((self.see()["state"], self.see()["words"]), ("ready", built.LIVE))

    def test_words_that_were_changed_before_publish_are_still_to_be_built(self):
        self.press()
        self.built()
        store.edit(self.article.pk, [{"do": "words", "part": "intro", "at": "text", "html": "Councils plant fewer now."}], number=0, press=uuid4().hex, user=self.user)
        self.article.refresh_from_db()
        queue.ask(self.website, WebsiteJob.PUBLISH, about=[queue.of_article(self.article.pk, version(self.article))], user=self.user)
        self.assertEqual((self.see()["state"], self.see()["words"], self.see()["newest"]), ("building", built.AGAIN, False))
        self.worker.finish(self.worker.claim(), "needs_founder", problem="site_does_not_build", again_in=3600)
        self.assertEqual((self.see()["state"], self.see()["words"], len(self.see()["pages"])), ("waiting", built.BEFORE, 2))
        WebsiteChange.objects.all().delete()
        self.assertEqual((self.see()["words"], self.see()["pages"]), (built.NOTHING_YET, []))

    def test_who_waits_behind_other_websites_reads_that(self):
        self.press()
        with mock.patch.object(queue, "minutes_in_line", return_value=25):
            now = self.see()
            self.assertEqual((now["state"], now["words"], now["pollAfterMs"]), ("building", built.IN_LINE.format(minutes=25), 4000))
            self.built()
            store.edit(self.article.pk, [{"do": "words", "part": "intro", "at": "text", "html": "Councils plant fewer now."}], number=0, press=uuid4().hex, user=self.user)
            self.assertEqual(self.press()["words"], f"{built.BEFORE} {built.IN_LINE.format(minutes=25)}")

    def test_who_waits_for_tomorrow_reads_that_and_may_publish(self):
        self.press()
        with mock.patch.object(queue, "money_is_spent", return_value=True):
            with mock.patch.object(queue, "minutes_in_line", return_value=25):
                now = self.see()
            self.assertIsNone(self.worker.claim())
            queue.ask(self.website, WebsiteJob.PUBLISH, about=[queue.of_article(self.article.pk, version(self.article))], user=self.user)
            self.assertEqual(self.see()["words"], built.BUILDING, "that begins today")
            self.assertEqual(self.worker.claim()["kind"], "publish")
        self.assertEqual((now["state"], now["pollAfterMs"]), ("building", 60_000))
        self.assertRegex(now["words"], r"^We built as many websites today as we can in one day, and begin with yours in about (an hour|\d+ hours)\. You can publish before that\.$")

    def test_what_is_in_the_way_is_said_and_what_was_there_stays(self):
        self.assertEqual((self.see()["state"], self.see()["words"]), ("none", built.NOT_NOW), "nobody asked")
        self.press()
        self.worker.finish(self.worker.claim(), "needs_founder", problem="site_does_not_build", again_in=3600)
        now = self.see()
        self.assertEqual((now["state"], now["pages"], now["pollAfterMs"]), ("waiting", [], 0))
        self.assertIn("doesn't build", now["words"])
        WebsiteJob.objects.all().delete()
        self.press()
        self.built(pages=())
        self.assertEqual((self.see()["state"], self.see()["words"]), ("none", built.NOT_KEPT))

    def test_a_website_comes_first(self):
        website_of, setup = self.website, self.website.website_setup
        setup.method, setup.method_version = {}, 0
        setup.save()
        job = WebsiteJob.objects.create(connection=website_of, kind="connect")
        self.assertIn("We are getting your website ready", self.press()["words"])
        WebsiteJob.objects.filter(pk=job.pk).update(state="needs_founder", problem="no_public_site")
        self.assertEqual((self.press()["state"], self.press()["words"] in ("", built.NOT_NOW)), ("none", False))
        self.assertTrue(self.app.http.get(self.url().replace("/built", "")).json()["canOpenBuilt"])
        website_of.state = "disconnected"
        website_of.save()
        self.assertEqual(self.press()["words"], built.CONNECT)
        self.assertFalse(self.app.http.get(self.url().replace("/built", "")).json()["canOpenBuilt"])

    def test_a_live_article_shows_how_it_went_there(self):
        self.press()
        self.built()
        WebsiteChange.objects.update(state="live")
        now = self.press()
        self.assertEqual((now["state"], now["words"], now["link"]), ("ready", built.LIVE, "https://ada.example/shop/blog/trees/"))
        WebsiteChange.objects.update(checked={"passed": True})          # It went live before there were such pages.
        now = self.press()
        self.assertEqual((now["state"], now["words"], now["link"], WebsiteJob.objects.count()), ("none", built.LIVE_THERE, "https://ada.example/shop/blog/trees/", 1))

    def test_one_that_no_visitor_found_yet_is_not_called_live(self):
        self.press()
        self.built()
        job = queue.ask(self.website, WebsiteJob.PUBLISH, about=[queue.of_article(self.article.pk, version(self.article))], user=self.user)
        WebsiteChange.objects.update(state="live", landed={"seen_live_at": ""}, made={"addresses": ["/blog/trees/"], "files": [{"path": "blog/trees.md"}]})
        self.worker.finish(self.worker.claim(), "needs_founder", problem="press_publish_at_host", link="https://host.example/ada")
        self.assertEqual((self.see()["words"], self.see()["link"]), (built.NOT_YET, ""), "it waits for a press at their host")
        WebsiteJob.objects.filter(pk=job.pk).update(state="done", problem="")
        self.assertEqual((self.see()["state"], self.see()["words"], self.see()["link"]), ("ready", built.ON_IT, ""), "nobody could look")
        queue.ask(self.website, WebsiteJob.DISCONNECT, user=self.user)
        self.assertEqual((self.see()["words"], self.see()["link"]), (built.ON_IT, ""))
        WebsiteChange.objects.update(landed={"seen_live_at": "2026-12-24T02:00:00+00:00"})
        self.assertEqual((self.see()["words"], self.see()["link"]), (built.LIVE, "https://ada.example/shop/blog/trees/"))

    def test_a_website_that_was_left_can_be_connected_again(self):
        self.press()
        self.built()
        WebsiteChange.objects.update(state="live", landed={"seen_live_at": "2026-12-24T02:00:00+00:00"}, checked={"passed": True, "pages": []})
        queue.ask(self.website, WebsiteJob.DISCONNECT, user=self.user)
        self.assertEqual(self.see()["words"], built.LIVE_THERE, "it is taken out last")
        WebsiteChange.objects.create(connection=self.website, kind="removal", number=2, state="live", takes_out=[str(WebsiteChange.objects.get().pk)])
        self.assertEqual((self.see()["state"], self.see()["words"], self.see()["link"]), ("none", "Your website is being disconnected.", ""))
        self.website.state = "disconnected"
        self.website.save()
        self.assertEqual((self.see()["state"], self.see()["words"], self.see()["link"]), ("none", built.CONNECT, ""))

    def test_one_that_was_tried_before_there_were_pages_is_built_once_more(self):
        self.press()
        self.built()
        WebsiteChange.objects.update(checked={"passed": True, "pictures": []})
        self.assertEqual(self.press()["state"], "building")

    def test_only_who_may_see_the_startup_opens_a_page_and_only_for_a_while(self):
        self.press()
        self.built()
        address = self.see()["pages"][0]["computer"]
        with mock.patch.object(built, "LIFETIME", -1):
            self.assertEqual(self.opened(address).status_code, 410)
        self.assertEqual(self.opened("/api/v1/my-startup/built-page/forged/").status_code, 410)
        self.assertEqual(self.opened(address).status_code, 200)
        with mock.patch.object(built, "may_read", return_value=False):
            self.assertEqual(self.opened(address).status_code, 410)
        self.storage.away = True
        with self.assertLogs("founder_articles.built", "ERROR"):
            gone = self.opened(address)
        self.assertEqual((gone.status_code, "script-src" in gone["Content-Security-Policy"]), (410, False))
        self.assertEqual(self.see()["state"], "ready")
        self.storage.away, self.storage.files = False, {}
        with self.assertLogs("founder_articles.built", "ERROR"):
            self.assertEqual(self.opened(address).status_code, 410)
        self.assertEqual(APIClient().get(self.url()).status_code, 401)

    def test_somebody_of_the_team_reads_and_builds_and_only_reads_while_nobody_owns_the_startup(self):
        self.press()
        self.built()
        mate = founder("bo")
        self.app = App(mate, self.company)
        with override_settings(MY_STARTUP_TEAM_ENABLED=True):
            for frozen, may_build in ((False, 200), (True, 404)):
                OrganizationContentConfig.objects.filter(organization=self.organization).update(pillar_strategy={"startup_team": {
                    "version": 1, "owner_user_id": self.user.pk, "frozen": frozen, "requests": [], "invite": None, "history": [],
                    "members": [{"user_id": mate.pk, "state": "active", "rights": {}}]}})
                page = self.see()["pages"][0]["computer"]
                self.assertEqual((self.opened(page).status_code, self.app.http.post(self.url()).status_code), (200, may_build))


class ShownTests(TestCase):
    def test_every_page_gets_a_plain_name_and_both_widths(self):
        rows = [{"page": page, "width": width, "address": f"website-adapter/1/2/{number}-{width}.html.gz"}
                for number, page in enumerate(("/", "/blog", "/blog/one")) for width in ("computer", "phone")]
        user = SimpleNamespace(pk=7)
        found = built.links(rows, {"home": "https://ada.example/", "articles_at": "/blog/"}, user=user, company_id=1)
        self.assertEqual([page["name"] for page in found], ["article", "articles", "home"])
        self.assertTrue(all(page["computer"] != page["phone"] for page in found))
        found = built.links(rows[:2], {"articles_at": "/"}, user=user, company_id=2)
        self.assertEqual([(page["name"], page["place"]) for page in found], [("articles", "/")], "some websites are a blog from the first page on")
        self.assertEqual(built.links([{"page": "/", "width": "phone", "address": ""}], {}, user=user, company_id=1), [])

    def test_the_script_goes_to_the_end_of_a_page_also_when_that_has_none(self):
        for page in ("<p>One</p>", "<html><body><p>One</p></body></html>"):
            shown = built.shown(page, width="computer", home="https://ada.example", places=["/</script>"], nonce="n")
            self.assertLess(shown.index("One"), shown.index("mlai-start"))
            self.assertEqual(shown.count("</script>"), 2)

    def test_letters_that_grow_when_they_are_made_small_move_nothing(self):
        shown = built.shown("<html><body><h1>İyi günler, İstanbul</h1></body></html>", width="phone", home="https://ada.example", places=["/"], nonce="n")
        self.assertIn("İstanbul</h1><script ", shown)
        self.assertTrue(shown.endswith("</script></body></html>"))
