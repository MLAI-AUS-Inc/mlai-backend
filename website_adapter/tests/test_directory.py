"""Directory v1, exercised through both HTTP boundaries with synthetic, private evidence."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import connection as database
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from founder_tools.models import VibeRaisingCompany

from .. import connecting, directory, granted, publishing, queue, trying
from ..directory_contract import CAPABILITY, PRIVATE, VIEWS, WIDTHS, digest
from ..models import WebsiteChange, WebsiteJob, WebsiteSetup
from .support import KEY, App, Worker, Written, change, founder, website

HOME = "https://example.test"
LIST, ARTICLE = HOME + "/news", HOME + "/news/one"
WEBSITE, PUBLISH = "/api/v1/my-startup/website/", "/api/v1/my-startup/publishing/"
DECIDE = WEBSITE + "directory/"
OPTIONS = dict(ROO_API_KEY=KEY, ARTICLES_DIRECTORY_V1_ENABLED=True, ARTICLES_DIRECTORY_EMPTY_ENABLED=True)


def manifest(job, variant):
    folder = f"website-adapter/{job['website']['id']}/{job['id']}/"
    views = []
    for name in VIEWS[variant]:
        for width in WIDTHS:
            path = {"list": "/news", "article": "/news/one"}.get(name, "/")
            label = f"d-{digest([scope(job), path])[:14]}-{variant}-{name.replace('_', '-')}-{width}"
            views.append({"target": name, "path": path, "width": width, "state": "available",
                          "assetId": f"{folder}{label}-aaaaaaaaaaaaaa.jpg", "sha256": "a" * 64})
    return {"variant": variant, "revision": job["request"][CAPABILITY]["revision"], "views": views}


def scope(job):
    return {**{k: job["request"][CAPABILITY][k] for k in ("generation", "connectionId", "organizationId", "repositoryId", "revision", "targetRevision")},
            "jobId": job["id"], "attempt": job["attempts"]}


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

    def connect(self, *, kind="new", comparison="match", missing=False, candidates=None, again=False, deployment=False):
        if not again:
            connecting.start_over(self.connection, self.user)
        self.assertIsNone(self.worker.claim("connect"))
        job = self.claim("connect")
        self.assertEqual(self.worker.post(job["id"] + "/token/", write=True).json()["problem"], "needs_a_person")
        self.setup = change("setup")
        self.setup["made"].update(digest="design", addresses=["/news"])
        if kind == "existing":
            self.setup.update(state="live", approved={"by": self.user.pk}, contents="")
            self.setup["made"]["files"] = []
        current, sample, empty = [manifest(job, name) for name in ("current", "sample", "empty")]
        if missing:
            sample["views"][0]["assetId"] = "website-adapter/somebody-else/picture.jpg"
        proof = {"state": comparison, "checkedAt": timezone.now().isoformat(), "reason": "Test comparison"}
        if deployment:
            proof["deployment"] = {"repositoryId": "42", "branch": "main", "folder": "", "url": HOME, "verified": True}
        result = {**scope(job), "kind": kind, "candidates": candidates or [], "comparison": proof, "setupId": self.setup["id"],
                  "setupDigest": "design", "methodDigest": digest(self.method), "preparedCommit": "c0",
                  "destination": {"requested": HOME, "resolved": HOME, "list": LIST, "title": "News", "folder": "",
                                  "branch": "main", "repository": "ada/site", "repositoryId": "42", "detailExample": ARTICLE,
                                  "articlePattern": "/news/{slug}"},
                  "emptyMessage": "No posts yet", "emptyRendition": "empty", "previews": [current, sample, empty], "changes_code": kind == "new"}
        response = self.worker.finish(job, "done", changes=[self.setup], result={"directory": result},
            setup={"method": self.method, "prepared_commit": "c0", "facts": {"address": HOME, "articles_at": "/news",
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
                  "articleUrl": ARTICLE, "articleDigest": "article", "preparedCommit": "c0", "previews": [manifest(job, "real")],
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

    def test_two_distinct_decisions_and_both_revisions_at_the_write_boundary(self):
        finish = self.worker.finish

        def with_destination(job, state, **kwargs):
            plan = job["request"][CAPABILITY]
            observed = {"repositoryId": plan["repositoryId"], "branch": plan["branch"], "folder": ""}
            kwargs["setup"]["facts"].update(
                host="vercel", build={"home": "/"},
                destination={**observed, "repository_id": plan["repositoryId"], "repository": "ada/site",
                             "build_folder": "", "base_path": "/", "host": "vercel", "online_branch": plan["branch"],
                             "source": HOME, "redirects": [], "job_id": job["id"], "attempt": 1, "commit": "c0",
                             "requested": HOME, "resolved": HOME, "target_revision": plan["targetRevision"]},
                comparison={"state": "match", "target_revision": plan["targetRevision"],
                            "checked_at": timezone.now().isoformat(), "reason": "matching_content"},
            )
            return finish(job, state, **kwargs)

        with patch.object(self.worker, "finish", side_effect=with_destination):
            self.connect()
        read = self.app.http.get(WEBSITE, {**self.base, "github": 1, "directory": 1}).json()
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
