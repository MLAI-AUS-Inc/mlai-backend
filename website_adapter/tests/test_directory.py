"""Directory v1, exercised through both HTTP boundaries with synthetic, private evidence."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import gzip
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import connection as database, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from founder_tools.models import VibeRaisingCompany

from .. import connecting, directory, granted, publishing, queue, tell, trying
from ..directory_contract import CAPABILITY, PRIVATE, VIEWS, WIDTHS, digest
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import KEY, App, Worker, Written, change, founder, website

HOME = "https://example.test"
LIST, ARTICLE = HOME + "/news", HOME + "/news/one"
WEBSITE, PUBLISH = "/api/v1/my-startup/website/", "/api/v1/my-startup/publishing/"
DECIDE = WEBSITE + "directory/"
OPTIONS = dict(ROO_API_KEY=KEY, ARTICLES_DIRECTORY_V1_ENABLED=True, ARTICLES_DIRECTORY_EMPTY_ENABLED=True)


def manifest(job, variant, pages=False):
    """``pages``: each view has its page as well as its picture."""
    folder = f"website-adapter/{job['website']['id']}/{job['id']}/"
    views = []
    for name in VIEWS[variant]:
        for width in WIDTHS:
            path = {"list": "/news", "article": "/news/one"}.get(name, "/")
            label = f"d-{digest([scope(job), path])[:14]}-{variant}-{name.replace('_', '-')}-{width}"
            views.append({"target": name, "path": path, "width": width, "state": "available",
                          "assetId": f"{folder}{label}-aaaaaaaaaaaaaa.jpg", "sha256": "a" * 64,
                          **({"snapshotId": f"{folder}{label}-bbbbbbbbbbbbbb.html.gz", "snapshotSha256": "b" * 64} if pages else {})})
    return {"variant": variant, "revision": job["request"][CAPABILITY]["revision"], "views": views}


def addresses(previews):
    """Every address that a screen can open, in order."""
    return [view[kind] for preview in previews for view in preview["views"] for kind in ("url", "page") if kind in view]


def scope(job):
    return {**{k: job["request"][CAPABILITY][k] for k in ("generation", "connectionId", "organizationId", "repositoryId", "revision", "targetRevision")},
            "jobId": job["id"], "attempt": job["attempts"]}


def shown_to_visitors(job):
    """Everybody can open the first article and the page that lists it, as ``directory_visits.observe`` sends it."""
    seen = {"state": "verified", "canonical": True, "fresh": True, "checkedAt": timezone.now().isoformat()}
    return {"directory": {**scope(job), "release": {
        "state": "verified", "landed": True, "intent": job["request"][CAPABILITY]["intent"], "releaseId": job["request"][CAPABILITY]["releaseId"],
        "targets": [{"url": LIST, "role": "list", **seen}, {"url": ARTICLE, "role": "article", "expectedVersion": "v1", **seen}],
        "pages": [{"address": "/news", "evidence": {"role": "list", "links": ["/news/one"]}},
                  {"address": "/news/one", "words": ["How to save", "The first paragraph."], "evidence": {"role": "article", "expectedVersion": "v1"}}]}}}


class DirectoryIdentityTests(SimpleTestCase):
    def test_private_correction_does_not_inherit_the_public_confirmation(self):
        from content_factory import founder_journey
        from .. import directory_jobs

        written = Written()
        article = written.write("Private correction", version="v2")
        row = SimpleNamespace(article_id=str(article.pk), article_version="v1", imported=False, made={"files": ["news"]},
                              landed={"directory_verified": "r", "directory_target": "site", "seen_live_at": "earlier"})
        site = SimpleNamespace(connection=SimpleNamespace(state="connected", State=SimpleNamespace(CONNECTED="connected")),
                               record=SimpleNamespace(facts={PRIVATE: {}}), newest=lambda name: row, on=[row],
                               is_live=lambda name: name == queue.of_article(article.pk, row.article_version),
                               jobs=[], publishing=lambda: [], not_there={}, brings_page=False, left=False,
                               address=lambda change: ARTICLE, to_open=lambda change: ARTICLE, standing={"state": "ready"})
        with patch.object(publishing, "Website", return_value=site), patch.object(publishing, "_written", return_value=written), \
                patch.object(directory_jobs, "target", return_value="site"):
            def library():
                return publishing.shown.article(site, str(article.pk), article.version, not_ready="", may=False)

            previous = library()
            self.assertEqual((previous["state"], previous["liveVersion"], previous["label"]),
                             ("changed", "v1", "Earlier version live · Latest edits private"))
            with patch.object(site, "record", None):
                self.assertEqual(library()["label"], "Live, without your last changes")
            edited = publishing.progress(None, article)
            self.assertEqual((edited["state"], edited["link"]), ("changed", ARTICLE))
            with patch("founder_articles.website.progress_of", return_value=edited):
                decision = founder_journey._published_article(SimpleNamespace(run_id="first"), article)
            self.assertEqual((decision["stage"], decision["state"], decision["runId"]), ("review", "your_turn", "first"))
            self.assertEqual(decision["action"]["id"], "review_draft")
            self.assertIn("private", decision["headline"])
            self.assertIn("earlier version is live", decision["body"])
            self.assertIsNone(decision["next"])
            self.assertFalse(founder_journey._makes_way(decision, None, SimpleNamespace(card=True), None))
            article.version = "v1"
            self.assertEqual(publishing.progress(None, article)["state"], "live")
            self.assertEqual(library()["label"], "Live")
            article.version = "v2"
            for key in ("directory_verified", "directory_target", "seen_live_at"):
                with self.subTest(key=key), patch.dict(row.landed, {key: ""}):
                    checking = publishing.progress(None, article)
                    self.assertEqual((checking["state"], checking["link"]), ("publishing", ""))
                    unconfirmed = library()
                    self.assertEqual((unconfirmed["label"], unconfirmed["liveVersion"]), ("Checking the public page", ""))
            with patch.object(row, "article_version", ""):
                self.assertEqual(library()["label"], "Awaiting public check")
            job = SimpleNamespace(kind=WebsiteJob.PUBLISH, state=WebsiteJob.NEEDS_FOUNDER, problem="needs_review_on_github",
                                  about=[queue.of_article(article.pk, article.version)], step="", link="https://github.com/ada/site/pull/1")
            site.jobs, site.publishing, site.host = [job], lambda: [job], ""
            with patch.dict(row.landed, {"directory_verified": ""}):
                self.assertEqual(library()["label"], "Waiting for approval")

    def test_byline_is_limited_to_the_saved_version_and_day(self):
        from ..directory_previews import with_title

        item = {"id": "a", "version": "v1", "day": "2026-12-29"}
        package = {"article_id": "a", "version": "v1", "date": item["day"], "title": "Garden",
                   "author": {"name": "Ada", "bio": "Private details", "picture": "private"}}
        self.assertEqual(with_title(item, package), {**item, "title": "Garden", "byline": "Ada"})
        for key in ("article_id", "version", "date"):
            self.assertEqual(with_title(item, {**package, key: "other"}), item)

    def test_return_to_draft_names_only_the_selected_saved_version(self):
        written = Written()
        saved = written.write("Current title", version="v2")
        written.write("Unrelated title")
        site = SimpleNamespace(connection=None, standing={"state": "ready"}, host="", record=None)
        with patch.object(publishing, "Website", return_value=site), patch.object(publishing, "_written", return_value=written), \
                patch.object(publishing.shown, "articles_page", return_value=None), \
                patch.object(publishing.shown, "article", side_effect=lambda site, pk, version, **kw: {"version": version, "state": "changed"}):
            selected = [str(saved.pk)]
            result = publishing.read(None, None, only=selected, directory=True)
            self.assertEqual(result["articles"], {selected[0]: {"state": "changed", "version": "v2", "title": "Current title"}})
            self.assertNotIn("title", publishing.read(None, None, only=selected)["articles"][selected[0]])
            with patch.object(written, "package_of", return_value={"title": "Later title", "version": "v3"}):
                self.assertNotIn("title", publishing.read(None, None, only=selected, directory=True)["articles"][selected[0]])

    def test_rendered_style_changes_require_review_but_grant_renewal_does_not(self):
        from .. import directory_jobs

        record = SimpleNamespace(facts={}, method={"type": "standard"})
        design = {"layoutDigest": "original", "sampleDigest": "same content"}
        with patch.object(directory_jobs, "target", return_value="site-1"):
            before = directory_jobs.revision(None, record, [], design)
            renewed = {**design, "previews": [{"expiresAt": "later"}], "preparedCommit": "another head"}
            self.assertEqual(before, directory_jobs.revision(None, record, [], renewed))
            self.assertNotEqual(before, directory_jobs.revision(None, record, [], {**design, "layoutDigest": "new menu"}))


class Fixture:
    pages = False                       # Whether the worker kept the pages as well as their pictures.

    def setUp(self):
        self.written, self.worker = Written(), Worker()
        replacing = patch.object(publishing, "_written", return_value=self.written)
        replacing.start()
        self.addCleanup(replacing.stop)
        self.article = self.written.write("How to save")
        self.user = founder()
        self.connection = website(self.user, ready=False)
        self.company = VibeRaisingCompany.objects.get(organization=self.connection.organization)
        self.app = App(self.user, self.company)
        self.base = {"company_id": str(self.company.pk)}
        self.day = publishing.day_of(self.connection.organization)
        self.method = {"format": "mlai-method-1"}

    def claim(self, kind):
        response = self.worker.post("claim/", kinds=[kind], capabilities=[CAPABILITY])
        self.assertEqual(response.status_code, 200, response.content)
        job = response.json()["job"]
        self.assertNotIn(PRIVATE, job["setup"]["facts"])
        self.assertNotIn(PRIVATE, job["request"])
        return job

    def get(self, route=WEBSITE, **query):
        answer = self.app.http.get(route, {**self.base, "directory": 1, **query})
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()["directory"]

    def send(self, route, body, status, app=None):
        response = (app or self.app).http.post(route, body, format="json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def say(self, action, **values):
        return {**self.base, "directoryRevision": self.get()["revision"], "requestId": str(uuid4()), "action": action, **values}

    def connect(self, *, kind="new", comparison="match", missing=False, candidates=None, again=False, deployment=False, same=False, folder="", **more):
        """``same``: the worker took the short way and made the pictures of the finished page once more."""
        if not again:
            connecting.start_over(self.connection, self.user)
        self.assertIsNone(self.worker.claim("connect"))
        job = self.claim("connect")
        self.assertEqual(self.worker.post(job["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
        self.setup = self.setup if same else change("setup")
        self.setup["made"].update(digest="design", addresses=["/news"])
        if kind == "existing":
            self.setup.update(state="live", approved={"by": self.user.pk}, contents="")
            self.setup["made"]["files"] = []
        current, sample, empty = [manifest(job, name, self.pages) for name in ("current", "sample", "empty")]
        if missing:
            sample["views"][0]["assetId"] = "website-adapter/somebody-else/picture.jpg"
        proof = {"state": comparison, "checkedAt": timezone.now().isoformat(), "reason": "Test comparison"}
        if deployment:
            proof["deployment"] = {"repositoryId": "42", "branch": "main", "folder": "", "url": HOME, "verified": True}
        result = {**scope(job), "kind": kind, "candidates": candidates or [], "comparison": proof, "setupId": self.setup["id"],
                  "setupDigest": "design", "methodDigest": digest(self.method), "preparedCommit": "c0",
                  "destination": {"requested": HOME, "resolved": HOME, "list": LIST, "title": "News", "folder": folder,
                                  "branch": "main", "repository": "ada/site", "repositoryId": "42", "detailExample": ARTICLE,
                                  "articlePattern": "/news/{slug}"},
                  "emptyMessage": "No posts yet", "emptyRendition": "empty", "previews": [current, sample, empty], "changes_code": kind == "new", **more}
        if kind == "unresolved":            # Nothing of it is kept, as the worker sends it.
            result = {key: value for key, value in result.items() if key not in ("setupId", "setupDigest", "methodDigest")}
            response = self.worker.finish(job, "done", result={"directory": result})
            self.assertEqual(response.status_code, 200, response.content)
            return self.get()
        response = self.worker.finish(job, "done", changes=[self.setup], result={"directory": result},
            setup={"method": self.method, "prepared_commit": "c0", "facts": {"address": HOME, "articles_at": "/news", "build": {"folder": folder},
                "article_address": "/news/{slug}", PRIVATE: {"accepted": True}}})
        self.assertEqual(response.status_code, 200, response.content)
        return self.get()

    def accept(self):
        preview = next(x["previewId"] for x in self.get()["actions"] if x["action"] == "accept")
        body = self.say("accept", previewId=preview)
        result = self.send(DECIDE, body, 200)
        self.assertEqual(result["directory"]["review"]["state"], "accepted")
        self.assertEqual(result["receipt"], self.send(DECIDE, body, 200)["receipt"])
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())
        return body

    def real(self):
        trying.start(self.connection, self.written.package_of(self.article), self.user)
        job = self.claim("check")
        self.assertEqual(self.worker.post(job["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
        proposal = job["request"][CAPABILITY]["proposal"]
        self.assertEqual(proposal["revision"], self.get()["revision"])
        article = change(article_id=str(self.article.pk), on_top_of=[self.setup["id"]] if self.setup["state"] == "waiting" else [])
        article["made"].update(date=self.day, digest="article", addresses=["/news/one"])
        self.entry = article["id"]
        result = {**scope(job), "setupId": self.setup["id"], "setupDigest": "design", "methodDigest": digest(self.method),
                  "entry": self.entry, "articleId": str(self.article.pk), "version": self.article.version, "day": self.day,
                  "packageDigest": digest(job["request"]["articles"][0]),
                  "articleUrl": ARTICLE, "articleDigest": "article", "preparedCommit": "c0", "previews": [manifest(job, "real", self.pages)],
                  "articlePaths": [f["path"] for f in article["made"]["files"]]}
        self.assertEqual(self.worker.finish(job, "done", changes=[article], result={"directory": result}).status_code, 200)

    def release(self, intent):
        state = self.get(PUBLISH)
        action = next(x for x in state["actions"] if x.get("intent") == intent)
        return {**self.base, "requestId": str(uuid4()), "directoryRevision": state["revision"],
                **{key: value for key, value in action.items() if key != "action"}}


@override_settings(**OPTIONS)
class Decisions(Fixture, TestCase):
    def test_no_website_stays_out_of_the_opt_in_contract(self):
        from .support import startup
        company = startup(self.user)
        self.assertIsNone(directory.summary_for(company.organization, self.user, company))

    @override_settings(ARTICLES_DIRECTORY_V1_ENABLED=False)
    def test_pilot_is_scoped_sticky_and_never_hands_an_existing_pr_to_an_old_worker(self):
        owner, company = self.user, self.company
        other = website(owner)
        other_company = VibeRaisingCompany.objects.get(organization=other.organization)
        self.assertIsNone(directory.summary_for(self.connection.organization, owner, company))
        old = WebsiteJob.objects.create(connection=self.connection, kind=WebsiteJob.PUBLISH,
                                        about=["setup:old"], request={"setup": "old"}, saved={"proposal": "already opened"})
        with self.settings(ARTICLES_DIRECTORY_ORGANIZATIONS={str(self.connection.organization_id)}):
            self.assertIsNone(directory.summary_for(other.organization, owner, other_company))
            self.assertEqual(directory.summary_for(self.connection.organization, owner, company)["review"]["state"], "superseded")
            self.assertIsNone(self.worker.claim("publish"))
            self.assertEqual(self.worker.post("claim/", kinds=["publish"], capabilities=[CAPABILITY]).status_code, 204)
            old.refresh_from_db()
            self.assertEqual((old.state, old.saved), (WebsiteJob.NEEDS_US, {"proposal": "already opened"}))
            self.assertFalse(self.get()["actions"])
            old.state = WebsiteJob.CANCELLED  # External reconciliation completed.
            old.save(update_fields=["state"])
            self.connect()
        self.assertEqual(self.get()["review"]["state"], "awaiting_review")
        self.send(PUBLISH, {**self.base, "articles": [], "articlesPage": self.setup["id"]}, 409)

    @override_settings(MY_STARTUP_TEAM_ENABLED=True)
    def test_publisher_can_release_only_after_manager_acceptance_and_revocation_stops_lease(self):
        self.connect()
        other = founder("bo")
        app = App(other, self.company)
        roster = {"version": 1, "owner_user_id": self.user.pk, "frozen": False, "requests": [], "invite": None, "history": [],
                  "members": [{"user_id": other.pk, "state": "active", "rights": {"publish": True}}]}
        config = OrganizationContentConfig.objects.filter(organization=self.connection.organization)
        config.update(pillar_strategy={"startup_team": roster})
        waiting = app.http.get(WEBSITE, {**self.base, "directory": 1}).json()
        self.assertFalse(waiting["canChange"])
        self.assertEqual(waiting["directory"]["access"], {"canManage": False, "canPublish": True, "blocker": ""})
        self.assertFalse(waiting["directory"]["actions"])
        self.assertFalse({*addresses(waiting["directory"]["previews"])} & {*addresses(self.get()["previews"])}, "each has their own")
        manager = self.accept()
        self.assertIn(app.http.post(DECIDE, manager, format="json").status_code, (403, 404))
        self.send(PUBLISH, self.release("empty"), 202, app)
        job = self.claim("publish")
        self.assertTrue(queue.may_write(queue.held(job["id"], self.worker.name, write=True)))
        roster["members"] = []
        config.update(pillar_strategy={"startup_team": roster})
        self.assertFalse(queue.may_write(queue.held(job["id"], self.worker.name, write=True)))

    def test_worker_cannot_move_branch_during_preparation(self):
        connecting.start_over(self.connection, self.user)
        job = self.claim("connect")
        self.assertEqual(self.worker.beat(job, setup={"branch": "other"}).status_code, 400)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.branch, "main")

    def test_only_private_commands_are_valid_at_the_decision_endpoint(self):
        self.connect()
        self.accept()
        for action in ("preview_article", "publish", "", "not_a_command"):
            self.send(DECIDE, self.say(action), 400)
        body = self.release("empty")
        with patch("website_adapter.directory.current_publisher", return_value=False):
            self.send(PUBLISH, body, 403)
        self.assertEqual(WebsiteJob.objects.count(), 1)

    def test_private_acceptance_and_legacy_guard(self):
        proposal = self.connect()
        self.assertNotIn("directory", self.app.website())
        self.assertNotIn("directory", self.app.see())
        summary = directory.summary_for(self.connection.organization, self.user, self.company)
        self.assertNotIn("previews", summary)
        self.assertEqual(summary["review"]["state"], "awaiting_review")
        self.send(DECIDE, self.say("accept", previewId="other"), 409)
        self.send(DECIDE, self.say("accept"), 409)
        saved = self.accept()
        self.send(DECIDE, {**saved, "action": "feedback", "note": "anything"}, 409)
        self.assertEqual(proposal["revision"], self.get()["revision"])
        self.send(PUBLISH, {**self.base, "articles": [], "articlesPage": self.setup["id"]}, 409)
        with self.settings(ARTICLES_DIRECTORY_V1_ENABLED=False):
            self.send(PUBLISH, {**self.base, "articles": [], "articlesPage": self.setup["id"]}, 409)
        self.assertNotIn("/image/", str(WebsiteSetup.objects.get().facts))
        self.assertEqual(WebsiteJob.objects.count(), 1)

    def test_unchanged_existing_still_needs_private_review_and_cannot_publish_empty(self):
        proposal = self.connect(kind="existing")
        self.assertEqual(proposal["review"]["state"], "awaiting_review")
        self.accept()
        self.assertFalse(any(a.get("intent") == "empty" for a in self.get()["actions"]))
        self.real()
        body = self.release("article")
        self.send(PUBLISH, body, 202)
        self.assertEqual(self.claim("publish")["request"]["setup"], "")

    def test_address_changes_retire_proofs_and_links(self):
        state = self.connect()
        link = state["previews"][1]["views"][0]["url"]
        with patch("core.firebase_utils.download_storage_object_bytes", return_value=b"jpeg"):
            self.assertEqual(self.app.http.get(link).status_code, 200)
            saved = self.accept()
            self.assertEqual(self.app.say(address="example.test/studio").status_code, 202)
            self.assertEqual(self.app.http.get(link).status_code, 410)
            self.assertEqual(self.get()["previews"], [])
            self.send(DECIDE, {**saved, "requestId": str(uuid4())}, 409)
            self.assertEqual(self.send(DECIDE, saved, 200)["receipt"]["revision"], state["revision"])

    def test_a_screen_that_asks_again_gets_the_same_addresses_for_an_hour(self):
        """It asks every minute or sooner. A page with another address loads again, and jumps back to its top while they read."""
        from founder_articles import built

        def in_the_article():
            seen = trying.seen(self.connection, str(self.article.pk), "v1")
            return [page[width] for page in built.links(seen["pages"], seen["website"], user=self.user, company_id=self.company.pk) for width in ("computer", "phone")]

        def opens(*links):
            with patch("core.firebase_utils.download_storage_object_bytes", return_value=gzip.compress(b"<html><body>News</body></html>")):
                return {self.app.http.get(link).status_code for link in links}

        self.pages, began = True, time.time()
        self.connect()
        self.accept()
        self.real()
        reads = [lambda: self.get()["previews"], lambda: self.get(PUBLISH)["previews"], in_the_article]
        website, publish, article = first = [read() for read in reads]
        self.assertEqual(len(addresses(publish)), 2 * sum(len(preview["views"]) for preview in publish), "a picture and a page of each")
        with patch("time.time", return_value=began + 59 * 60):
            self.assertEqual([read() for read in reads], first)
        with patch("time.time", return_value=began + 61 * 60):
            later = [read() for read in reads]
            self.assertFalse({*addresses(later[1]), *later[2]} & {*addresses(publish), *article})
            self.assertEqual(opens(*addresses(publish), *article), {200}, "what is on the screen stays good for another hour")
        for preview in (publish[-1], later[1][-1]):
            for after, answer in ((-2, 200), (2, 410)):
                with patch("time.time", return_value=datetime.fromisoformat(preview["expiresAt"]).timestamp() + after):
                    self.assertEqual(opens(*addresses([preview])[:2]), {answer}, "the end that a screen reads is the true one")

    def test_feedback_is_one_private_replacement_and_invalidates_the_previous_review(self):
        self.connect()
        accepted = self.accept()
        self.send(DECIDE, self.say("feedback", note=""), 400)
        body = self.say("feedback", note="Use the existing typography")
        first = self.send(DECIDE, body, 202)
        self.assertEqual(first["receipt"], self.send(DECIDE, body, 202)["receipt"])
        self.assertEqual(self.get()["review"]["state"], "preparing")
        self.assertEqual(self.get()["access"], {"canManage": True, "canPublish": True, "blocker": "preparing"})
        self.send(DECIDE, {**accepted, "requestId": str(uuid4())}, 409)
        self.assertEqual(self.claim("connect")["request"][CAPABILITY]["feedback"], body["note"])
        self.assertEqual(WebsiteJob.objects.count(), 2)

    def test_wrong_site(self):
        self.assertEqual(self.connect(comparison="differs")["actions"], [{"action": "correct_source", "navigationOnly": True}])
        self.send(DECIDE, self.say("correct_source"), 400)

    def test_unknown_requires_independent_deployment_after_recheck(self):
        self.connect(comparison="unknown", deployment=True)
        self.send(DECIDE, self.say("confirm_destination"), 409)
        self.send(DECIDE, self.say("recheck"), 202)
        self.connect(comparison="unknown", deployment=True, again=True)
        result = self.send(DECIDE, self.say("confirm_destination"), 200)
        self.assertTrue(result["directory"]["comparison"]["confirmed"])
        self.accept()

    def test_a_page_that_was_not_finished_can_be_made_once_more(self):
        """It said that one of us had to look at "an existing change", with nothing to press, and nobody had heard of it."""
        page = self.connect(kind="unresolved", candidates=[{"id": "news", "title": "News", "url": LIST}], blockedStep="check_selection")
        self.assertEqual((page["review"]["state"], page["progress"]["actor"], page["access"]["blocker"]), ("superseded", "manager", ""))
        self.assertEqual((page["actions"], page["progress"]["words"]), ([{"action": "recheck"}], directory._UNFINISHED))
        self.send(DECIDE, self.say("select", candidateId="news"), 409)
        self.send(DECIDE, self.say("recheck"), 202)
        self.assertEqual((self.get()["review"]["state"], self.get()["actions"]), ("preparing", []))
        self.assertEqual(self.connect(again=True)["review"]["state"], "awaiting_review")

    def test_another_list_can_be_chosen_while_the_page_is_reviewed(self):
        both = [{"id": "news", "title": "News", "url": LIST + "/"}, {"id": "blog", "title": "Blog", "url": HOME + "/blog"}]
        self.assertNotIn({"action": "select"}, self.connect(candidates=both[:1])["actions"])
        self.assertIn({"action": "select"}, self.connect(candidates=both)["actions"])
        self.accept()
        self.assertIn({"action": "select"}, self.get()["actions"])
        self.send(DECIDE, self.say("select", candidateId="news"), 409)
        self.send(DECIDE, self.say("select", candidateId="blog"), 202)
        self.assertEqual(self.claim("connect")["request"][CAPABILITY]["candidateId"], "blog")

    def test_no_other_page_is_offered_while_articles_of_ours_are_in_their_code(self):
        """They would stay at the older address. Each of these presses was refused, and still on the screen."""
        both = [{"id": "news", "title": "News", "url": LIST}, {"id": "blog", "title": "Blog", "url": HOME + "/blog"}]
        WebsiteChange.objects.create(connection=self.connection, number=1, kind="article", article_id=str(self.article.pk), article_version="v1",
                                     state="live", made={"files": [{"path": "news/one.md"}]})
        self.assertEqual({item["action"] for item in self.connect(kind="existing", candidates=both)["actions"]}, {"accept", "retry_preview"})
        unsure = self.connect(kind="unresolved", candidates=both, blockedStep="select", again=self.send(DECIDE, self.say("retry_preview"), 202))
        self.assertEqual((unsure["review"]["state"], unsure["actions"]), ("superseded", [{"action": "recheck"}]))

    def test_an_older_branch_of_ours_holds_nobody_up(self):
        self.assertEqual(self.connect(olderProposals=["content/old"])["review"]["state"], "awaiting_review")

    def test_a_folder_that_nobody_chose_is_the_one_we_found(self):
        self.assertEqual(self.connect(folder="apps/web")["review"]["state"], "awaiting_review")
        self.assertEqual(self.get()["destination"]["folder"], "apps/web")
        type(self.connection).objects.update(app_root="apps/docs")
        self.assertNotEqual(self.get()["review"]["state"], "awaiting_review")

    def test_the_promise_to_tell_is_only_made_where_it_is_kept(self):
        connecting.start_over(self.connection, self.user)
        with self.settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True):
            self.assertEqual(self.get()["progress"]["words"], directory._LEAVE)
        with self.settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=False):
            self.assertNotIn("words", self.get()["progress"])

    def test_a_founder_who_left_hears_how_it_ended(self):
        """Our screens said so, and nobody wrote: the page was ready, or wasn't, and they had to come and look."""
        both = [{"id": "news", "title": "News", "url": LIST}, {"id": "blog", "title": "Blog", "url": HOME + "/blog"}]

        def heard():
            for _ in range(2):
                self.assertEqual(tell.sweep()["status"], "completed")
            written = OrganizationContentConfig.objects.get(organization=self.connection.organization).pillar_strategy or {}
            letters = [(row["subject"], row["body"], row["button"]) for row in (written.get("founder_notices") or {}).get("outbox", {}).values() if row["channel"] == "email"]
            return letters, [row["details"]["problem"] for row in (written.get("ops_alerts") or {}).values()]

        for how, subject, body, button, staff in (
                ({}, "Your articles page is ready to check", "private preview", "See my articles page", []),
                ({"kind": "existing"}, "Your articles page is ready to check", "private preview", "See my articles page", []),
                ({"kind": "unresolved", "blockedStep": "select", "candidates": both}, "Choose where your articles go", "more than one page", "Choose the page", []),
                ({"kind": "unresolved", "blockedStep": "check_selection"}, "Your articles page isn't ready yet", "Check again", "Open MLAI", ["articles_page_unfinished"]),
                ({"missing": True}, "Your articles page isn't ready yet", "Make a new one", "Open MLAI", ["articles_page_unfinished"]),
                ({"comparison": "unknown"}, "Check that this is your website", "both pictures", "Check my website", ["articles_page_uncertain"]),
                ({"comparison": "differs"}, "Check that this is your website", "both pictures", "Check my website", [])):
            with self.subTest(how), transaction.atomic():
                with self.settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True, COMMUNITY_CHAT_FRONTEND_URL="https://chat.mlai.au"):
                    connecting.start_over(self.connection, self.user)
                    self.assertEqual(heard(), ([], []), "nothing while we work")
                    self.connect(again=True, **how)
                    [told], staffed = heard()
                self.assertEqual((told[0], told[2], staffed), (subject, button, staff))
                self.assertIn(body, told[1])
                transaction.set_rollback(True)

    def test_nobody_hears_of_a_page_that_moved_on(self):
        with self.settings(MY_STARTUP_TRANSITION_NOTIFICATIONS_ENABLED=True), patch("content_factory.founder_transitions.notify_website_work") as sent:
            self.connect()
            self.accept()
            tell.sweep()
            self.connect()
            self.send(DECIDE, self.say("feedback", note="Use wider cards"), 202)
            tell.sweep()
            sent.assert_not_called()
            self.assertEqual(WebsiteJob.objects.filter(state="done", told="done").count(), 2, "and it isn't asked again")

    def test_select_only_offered_destination(self):
        self.connect(kind="unresolved", candidates=[{"id": "news", "title": "News", "url": LIST}])
        self.send(DECIDE, self.say("select", candidateId="other"), 409)
        self.send(DECIDE, self.say("select", candidateId="news"), 202)
        self.assertEqual(self.claim("connect")["request"][CAPABILITY]["candidateId"], "news")

    def test_missing_width_or_cross_tenant_asset_blocks_review(self):
        result = self.connect(missing=True)
        self.assertEqual(result["review"]["state"], "preview_unavailable")
        self.send(DECIDE, self.say("accept", previewId=result["previews"][1]["previewId"]), 409)
        self.send(DECIDE, self.say("retry_preview"), 202)

    def test_wrong_day_stale_article_and_wrong_variant(self):
        self.connect()
        self.accept()
        self.real()
        body = self.release("with_article")
        self.send(PUBLISH, {**body, "day": "1999-01-01"}, 409)
        self.send(PUBLISH, {**body, "previewId": self.release("empty")["previewId"]}, 409)
        self.article.version = "v2"
        self.send(PUBLISH, body, 409)
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_pauses_and_checks_do_not_look_like_permission_loss(self):
        site = self.connect()
        self.assertEqual(site["access"], {"canManage": True, "canPublish": True, "blocker": ""})
        self.assertNotIn("access", directory.summary_for(self.company.organization, self.user, self.company))
        self.assertEqual(self.app.website()["title"], "Articles page")
        self.accept()
        with self.settings(ARTICLES_DIRECTORY_WRITES_PAUSED=True):
            paused = self.get(PUBLISH)
            self.assertEqual(paused["access"], {"canManage": True, "canPublish": True, "blocker": "paused"})
            self.assertFalse(any(item["action"] in ("publish", "preview_article") for item in paused["actions"]))
        trying.start(self.connection, self.written.package_of(self.article), self.user)
        checking = self.get(PUBLISH)
        self.assertEqual(checking["access"]["blocker"], "checking")
        self.assertFalse(any(item["action"] == "preview_article" for item in checking["actions"]))

    def test_connection_pause_and_lost_access_have_distinct_explanations(self):
        self.connect()
        for state, why in ((self.connection.State.PAUSED, "paused"), (self.connection.State.REVOKED, "disconnected")):
            type(self.connection).objects.filter(pk=self.connection.pk).update(state=state)
            directory = self.get()
            self.assertEqual(directory["access"]["blocker"], why)
            self.assertFalse(directory["actions"])

    def test_a_question_for_the_founder_does_not_report_an_ordinary_wait(self):
        connecting.start_over(self.connection, self.user)
        job = self.claim("connect")
        answer = self.worker.finish(job, "needs_founder", problem="choose_website", result={"choices": ["apps/site", "docs"]})
        self.assertEqual(answer.status_code, 200, answer.content)
        question = self.get()
        self.assertEqual(question["progress"]["phase"], "needs_founder")
        self.assertEqual(question["access"]["blocker"], "")
        self.assertEqual([item["folder"] for item in self.app.website()["choices"]], ["apps/site", "docs"])

    def test_both_request_orders_preserve_one_immutable_release(self):
        self.connect()
        self.accept()
        self.real()
        empty, full = self.release("empty"), self.release("with_article")
        first = self.send(PUBLISH, full, 202)
        self.assertEqual(first["directory"]["access"]["blocker"], "publishing")
        self.assertEqual(first["receipt"], self.send(PUBLISH, full, 202)["receipt"])
        self.send(PUBLISH, {**empty, "requestId": full["requestId"]}, 409)
        self.send(PUBLISH, empty, 409)
        self.assertIsNone(self.worker.claim("publish"))
        job = self.claim("publish")
        self.assertTrue(queue.may_write(queue.held(job["id"], self.worker.name, write=True)))
        self.worker.finish(job, "needs_us", problem="needs_a_person")
        self.assertEqual(self.get()["access"]["blocker"], "needs_us")
        self.send(PUBLISH, empty, 409)
        self.assertEqual(WebsiteJob.objects.filter(kind="publish").count(), 1)

    def test_empty_first_then_revocation_pause_and_expired_lease(self):
        self.connect()
        self.accept()
        self.real()
        empty, full = self.release("empty"), self.release("with_article")
        with self.settings(ARTICLES_DIRECTORY_EMPTY_ENABLED=False):
            self.send(PUBLISH, empty, 409)
        self.send(PUBLISH, empty, 202)
        self.send(PUBLISH, full, 409)
        job = self.claim("publish")
        self.assertEqual(job["request"]["articles"], [])

        def writable():
            return queue.may_write(queue.held(job["id"], self.worker.name, write=True))

        self.assertTrue(writable())
        with self.settings(ARTICLES_DIRECTORY_WRITES_PAUSED=True):
            self.assertFalse(writable())
        with patch("founder_tools.startup_team.current_publisher", return_value=False):
            self.assertFalse(writable())
        granted.taken_away(type(self.connection).objects.filter(pk=self.connection.pk))
        self.assertFalse(writable())
        WebsiteJob.objects.filter(pk=job["id"]).update(lease_until=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.worker.beat(job).status_code, 409)

    def test_already_merged_host_wait_can_be_verified_during_write_pause(self):
        self.connect()
        self.accept()
        self.send(PUBLISH, self.release("empty"), 202)
        job = self.claim("publish")
        changes = [{"id": self.setup["id"], "state": "live", "landed": {"commit": "branch", "address": LIST}}]
        self.assertEqual(self.worker.finish(job, "needs_founder", problem="press_publish_at_host", changes=changes).status_code, 200)
        with self.settings(ARTICLES_DIRECTORY_WRITES_PAUSED=True):
            release = self.get()["release"]
            self.assertEqual(release["state"], "awaiting_host")
            self.send(DECIDE, self.say("verify", releaseId=release["releaseId"]), 202)
            verify = self.claim("publish")
            self.assertTrue(verify["request"][CAPABILITY]["verifyOnly"])
            self.assertEqual(self.worker.post(verify["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
            self.assertEqual(WebsiteJob.objects.get(pk=job["id"]).state, WebsiteJob.CANCELLED)

    def test_partial_visibility_then_visitor_only_retry(self):
        self.connect()
        self.accept()
        self.real()
        real = next(p for p in self.get(PUBLISH)["previews"] if p["variant"] == "real")
        self.assertEqual(real["articles"][0]["title"], "How to save")
        body = self.release("with_article")
        self.assertEqual(body["articles"], [{"id": str(self.article.pk), "version": "v1"}])
        self.send(PUBLISH, body, 202)
        job = self.claim("publish")
        landed = {"commit": "merged", "seen_live_at": timezone.now().isoformat()}
        changes = [{"id": key, "state": "live", "landed": {**landed, "address": url}}
                   for key, url in [(self.setup["id"], LIST), (self.entry, ARTICLE)]]
        targets = [{"url": LIST, "state": "stale", "checkedAt": timezone.now().isoformat()},
                   {"url": ARTICLE, "state": "verified", "expectedVersion": "v1", "checkedAt": timezone.now().isoformat()}]
        for target, role in zip(targets, ("list", "article")):
            target.update(canonical=True, fresh=True, role=role)
        pages = [{"address": "/news", "evidence": {"role": "list", "links": ["/news/one"]}},
                 {"address": "/news/one", "words": ["How to save", "The first paragraph."], "evidence": {"role": "article", "expectedVersion": "v1"}}]
        result = {"directory": {**scope(job), "release": {"state": "verified", "landed": True, "targets": targets, "pages": pages, "intent": "with_article",
                                           "releaseId": job["request"][CAPABILITY]["releaseId"]}}}
        self.assertEqual(self.worker.finish(job, "done", changes=changes, result=result).status_code, 200)
        self.assertFalse(any(row.landed.get("seen_live_at") for row in WebsiteChange.objects.all()))
        release = self.get()["release"]
        self.assertEqual(release["state"], "partial")
        self.assertEqual([item["state"] for item in release["targets"]], ["stale", "verified"])
        self.assertEqual(self.get()["access"]["blocker"], "verification")
        self.assertEqual(publishing.progress(self.connection.organization, self.article)["link"], "")
        body = self.say("verify", releaseId=release["releaseId"])
        self.send(DECIDE, body, 202)
        self.send(DECIDE, body, 202)
        verify = self.claim("publish")
        self.assertTrue(verify["request"][CAPABILITY]["verifyOnly"])
        self.assertEqual(self.worker.post(verify["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
        for target in targets:
            target.update(state="verified", checkedAt=timezone.now().isoformat())
        from ..directory_contract import verified
        plan = verify["request"][CAPABILITY]
        now = timezone.now()
        self.assertTrue(verified(plan, result["directory"]["release"], now, now))
        self.assertFalse(verified(plan, result["directory"]["release"], now, now, package={"title": "Other article"}))
        pages[1]["words"] = ["How to save"]
        self.assertFalse(verified(plan, result["directory"]["release"], now, now))
        pages[1]["words"].append("The first paragraph.")
        pages[0]["evidence"]["links"] = ["/news/another"]
        self.assertFalse(verified(plan, result["directory"]["release"], now, now))
        pages[0]["evidence"]["links"] = ["/news/one"]
        pages[1]["evidence"]["expectedVersion"] = "v0"
        self.assertFalse(verified(plan, result["directory"]["release"], now, now))
        pages[1]["evidence"]["expectedVersion"] = "v1"
        result["directory"].update(scope(verify))
        self.assertEqual(self.worker.finish(verify, "done", result=result).status_code, 200)
        self.assertEqual(self.get()["release"]["state"], "verified")
        self.assertTrue(all(row.landed.get("seen_live_at") for row in WebsiteChange.objects.all()))
        self.assertEqual(WebsiteJob.objects.filter(kind="publish").count(), 2)
        self.article.title, self.article.version = "Later private edits", "v2"
        selected = self.app.http.get(PUBLISH, {**self.base, "directory": 1, "article": str(self.article.pk)}).json()
        item = selected["articles"][str(self.article.pk)]
        self.assertEqual((item["title"], item["liveVersion"], item["version"]), ("Later private edits", "v1", "v2"))
        self.assertEqual(publishing.progress(self.connection.organization, self.article)["state"], "changed")
        public = self.get(PUBLISH)["release"]["articles"]
        self.assertEqual(public, [{"id": str(self.article.pk), "version": "v1", "title": "How to save", "day": self.day}])
        removal = self.app.leaving(self.article)["article"]
        self.assertEqual(removal["list"][0]["title"], "How to save")
        self.assertIn("saved writing", removal["words"])
        self.assertIn("Remove article", removal["button"])


@override_settings(**OPTIONS)
class Race(Fixture, TransactionTestCase):
    def test_two_devices_requesting_different_effects(self):
        self.connect()
        self.accept()
        self.real()
        calls = [(App(self.user, self.company), self.release(intent)) for intent in ("empty", "with_article")]

        def send(call):
            try:
                return call[0].http.post(PUBLISH, call[1], format="json").status_code
            finally:
                database.close()

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(sorted(pool.map(send, calls)), [202, 409])
        self.assertEqual(WebsiteJob.objects.filter(kind="publish").count(), 1)


@override_settings(**OPTIONS, WEBSITE_GITHUB_CONNECTION_V1=True)
class IntegratedRelease(Fixture, TestCase):
    """A worker and publisher must satisfy both reviews on a jointly enrolled site."""

    def setUp(self):
        from .. import authority

        super().setUp()
        authority.remember(self.connection, address_reviewed=True)
        self.connection.capabilities["github_user_id"] = "801"
        self.connection.save(update_fields=["capabilities"])
        self.grant = self.enterContext(patch("website_adapter.destination.fresh_grant", return_value=True))

    def claim(self, kind):
        response = self.worker.post("claim/", kinds=[kind], capabilities=[CAPABILITY, "github_v1"])
        self.assertEqual(response.status_code, 200, response.content)
        job = response.json()["job"]
        plan = job["request"][CAPABILITY]
        self.assertTrue(plan["githubV1"])
        self.assertTrue(plan["directoryV1"])
        return job

    def connect(self, **how):
        """The worker sends both comparisons. They come from the same two pictures."""
        finish, state = self.worker.finish, how.get("comparison", "match")

        def with_destination(job, ended, **kwargs):
            plan = job["request"][CAPABILITY]
            observed = {"repositoryId": plan["repositoryId"], "branch": plan["branch"], "folder": ""}
            kwargs["setup"]["facts"].update(
                host="vercel", build={"home": "/"},
                destination={**observed, "repository_id": plan["repositoryId"], "repository": "ada/site",
                             "build_folder": "", "base_path": "/", "host": "vercel", "online_branch": plan["branch"],
                             "source": HOME, "redirects": [], "job_id": job["id"], "attempt": 1, "commit": "c0",
                             "requested": HOME, "resolved": HOME, "target_revision": plan["targetRevision"]},
                comparison={"state": state, "target_revision": plan["targetRevision"], "checked_at": timezone.now().isoformat(),
                            "reason": "matching_content" if state == "match" else "short_page",
                            **({"deployment": {**observed, "verified": True, "source": "github_deployment", "url": HOME}} if how.get("deployment") else {})},
            )
            return finish(job, ended, **kwargs)

        with patch.object(self.worker, "finish", side_effect=with_destination):
            return super().connect(**how)

    def both(self):
        return self.app.http.get(WEBSITE, {**self.base, "github": 1, "directory": 1}).json()

    def press(self, action, status=202, **values):
        """A press on the Website screen, where GitHub's half is."""
        body = {**self.base, "version": 1, "requestId": str(uuid4()), "attemptId": None, "action": action,
                "expectedTargetRevision": self.both()["githubAccess"]["targetRevision"], **values}
        response = self.app.http.post(WEBSITE + "?github=1&directory=1", body, format="json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def test_checking_again_keeps_the_finished_page(self):
        """It threw the page away, and made the founder wait for another 40 minutes."""
        self.connect()
        self.accept()
        before, page = self.both(), self.setup["id"]
        self.press("recheck")
        job = WebsiteJob.objects.get(state="queued")
        plan = job.request[CAPABILITY]
        self.assertEqual((plan["action"], plan["proposal"]["setupId"]), ("recheck", page))
        self.assertEqual(WebsiteSetup.objects.get().method, self.method)
        self.connection.refresh_from_db()
        self.assertEqual(self.both()["githubAccess"]["targetRevision"], before["githubAccess"]["targetRevision"])
        after = self.connect(again=True, same=True)
        self.assertEqual((after["revision"], after["review"]["state"]), (before["directoryRevision"], "accepted"))

    def test_checking_again_begins_from_the_start_when_there_is_no_finished_page(self):
        for how in ({"kind": "unresolved", "blockedStep": "check_selection"}, {}):
            with self.subTest(how), patch.object(connecting, "start_over", wraps=connecting.start_over) as again:
                if how:
                    with patch.object(self.worker, "finish", wraps=self.worker.finish):
                        Fixture.connect(self, **how)
                else:
                    self.connect(again=True)
                    WebsiteChange.objects.update(state="dropped")
                again.reset_mock()
                self.press("recheck")
                again.assert_called_once()

    def test_both_halves_ask_for_the_same_press_when_there_is_no_page_yet(self):
        """Apps from before the newer screens show the articles page only after a comparison. They stood at "We need help
        checking your site" with nothing to press, also where the founder only had to choose a list."""
        both = [{"id": "news", "title": "News", "url": LIST}, {"id": "blog", "title": "Blog", "url": HOME + "/blog"}]

        def halves():
            read = self.both()
            return (read["githubAccess"]["phase"], read["githubAccess"]["action"], read["githubDestination"]["comparison"]["state"],
                    [each["action"] for each in read["directory"]["actions"]])

        for how, expected in (
                ({"blockedStep": "check_selection"}, ("attention", "recheck", "unknown", ["recheck"])),
                ({"blockedStep": "check_selection", "comparison": "unknown"}, ("attention", "recheck", "unknown", ["recheck"])),
                ({"blockedStep": "select", "candidates": both}, ("prepared", "open_directory", "match", ["select"])),
                ({"blockedStep": "select", "candidates": both, "comparison": "unknown"}, ("prepared", "open_directory", "unknown", ["select"]))):
            with self.subTest(how), transaction.atomic():
                Fixture.connect(self, kind="unresolved", **how)
                self.assertEqual(halves(), expected)
                self.assertFalse(self.both()["githubAccess"]["canPublish"])
                transaction.set_rollback(True)
        Fixture.connect(self, kind="unresolved", blockedStep="check_selection")
        self.assertEqual(self.press("recheck")["githubAccess"]["action"], "view_progress")
        self.assertEqual(self.connect(again=True)["review"]["state"], "awaiting_review")

    def test_a_write_that_nobody_finished_is_for_us_to_look_at(self):
        """Another preparation is refused there, so no half offers one."""
        Fixture.connect(self, kind="unresolved", blockedStep="check_selection")
        WebsiteChange.objects.create(connection=self.connection, number=1, kind="article", article_id=str(self.article.pk), article_version="v1", state="publishing")
        self.press("recheck", 409)
        read = self.both()
        self.assertEqual((read["githubAccess"]["action"], read["directory"]["progress"]["phase"], read["directory"]["actions"]), ("open_directory", "needs_us", []))

    def test_whose_website_it_is_has_to_be_said_only_once(self):
        """First on the Website screen, then a second look, then twice more: all for the same two pictures."""
        unsure = self.connect(comparison="unknown", deployment=True)
        self.assertEqual(unsure["review"]["state"], "destination_pending")
        self.assertEqual(self.both()["githubAccess"]["action"], "confirm_destination")
        said = self.press("confirm_destination", directoryRevision=self.both()["githubDestination"]["revision"])
        self.assertEqual((said["githubAccess"]["action"], said["directory"]["review"]["state"]), ("open_directory", "awaiting_review"))
        self.accept()
        self.real()
        self.send(PUBLISH, self.release("with_article"), 202)
        job = self.claim("publish")
        self.assertTrue(job["request"][CAPABILITY]["confirmed"])
        revisions = {"target_revision": job["request"][CAPABILITY]["targetRevision"], "directory_revision": job["request"][CAPABILITY]["revision"]}
        self.assertTrue(queue.may_write(queue.held(job["id"], self.worker.name, write=True), **revisions))

    def test_a_comparison_without_a_record_of_their_host_cannot_be_waved_through(self):
        self.connect(comparison="unknown")
        self.assertEqual(self.both()["githubAccess"]["action"], "recheck")
        self.press("confirm_destination", 409, directoryRevision=self.both()["githubDestination"]["revision"])

    def test_every_article_makes_a_new_commit_and_it_is_still_the_same_website(self):
        self.connect()
        self.accept()
        self.real()
        before = self.both()["githubDestination"]["revision"]
        self.send(PUBLISH, self.release("with_article"), 202)
        job = self.claim("publish")
        revisions = {"target_revision": job["request"][CAPABILITY]["targetRevision"], "directory_revision": job["request"][CAPABILITY]["revision"]}
        WebsiteSetup.objects.update(prepared_commit="c1")           # Somebody looked at another article meanwhile.
        self.assertTrue(queue.may_write(queue.held(job["id"], self.worker.name, write=True), **revisions))
        self.assertEqual(self.worker.finish(job, "done", changes=[
            {"id": key, "state": "live", "landed": {"commit": "c2", "address": url}} for key, url in ((self.setup["id"], LIST), (self.entry, ARTICLE))],
            result=shown_to_visitors(job)).status_code, 200)
        self.assertEqual(self.get()["release"]["state"], "verified")
        WebsiteSetup.objects.update(prepared_commit="c2")
        self.assertEqual(self.both()["githubDestination"]["revision"], before)
        self.assertEqual(self.both()["githubAccess"]["action"], "open_directory")
        self.assertIn({"action": "preview_article"}, self.get(PUBLISH)["actions"])

    def test_who_has_to_sign_in_again_is_told_so(self):
        self.connect()
        self.grant.return_value = False
        self.assertEqual(self.get()["access"]["blocker"], "disconnected")

    def test_two_distinct_decisions_and_both_revisions_at_the_write_boundary(self):
        self.connect()
        read = self.both()
        self.assertEqual(read["directory"]["revision"], read["directoryRevision"])
        self.assertNotEqual(read["githubDestination"]["revision"], read["directoryRevision"])
        self.accept()
        self.real()
        self.send(PUBLISH, self.release("with_article"), 202)
        job = self.claim("publish")
        lease = queue.held(job["id"], self.worker.name, write=True)
        plan = job["request"][CAPABILITY]
        self.assertEqual(plan["targetRevision"], read["githubAccess"]["targetRevision"])
        self.assertEqual(plan["githubRevision"], read["githubDestination"]["revision"])
        self.assertEqual(plan["revision"], read["directoryRevision"])
        revisions = dict(target_revision=plan["targetRevision"], directory_revision=plan["revision"])
        self.assertTrue(queue.may_write(lease, **revisions))
        self.assertFalse(queue.may_write(lease, **{**revisions, "directory_revision": plan["githubRevision"]}))
        self.assertFalse(queue.may_write(lease, **{**revisions, "target_revision": "previous"}))
        self.grant.return_value = False
        self.assertFalse(queue.may_write(lease, **revisions))
