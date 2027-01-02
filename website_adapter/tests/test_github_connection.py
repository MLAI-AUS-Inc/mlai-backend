"""The negotiated GitHub journey. Exercise real requests with a private fake provider."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from threading import Barrier, Event
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.db import connection as database
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from founder_tools import membership
from founder_tools.profile_fields import PROFILE_KEY
from integrations.models import GitHubInstallation

from .. import authority, connecting, destination, github_actions, granted, queue, repositories, shown_home, trips
from ..models import WebsiteChange, WebsiteJob
from .support import App, change, founder, startup, website
from .test_connecting import ON, _Founder


@override_settings(**ON, WEBSITE_GITHUB_CONNECTION_V1=True)
class ConnectionJourney(_Founder):
    def read(self, app=None):
        response = (app or self.app).http.get("/api/v1/my-startup/website", {
            "company_id": str(self.company.pk), "github": 1, "directory": 1})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def envelope(self, action, **fields):
        access = self.read()["githubAccess"]
        return {"version": 1, "requestId": uuid4().hex, "attemptId": access["attemptId"], "action": action,
                "expectedTargetRevision": access["targetRevision"], **fields}

    def claim(self, kind="connect"):
        self.assertIsNone(self.worker.claim(kind), "a legacy worker cannot take a protected job")
        answer = self.worker.post("claim/", kinds=[kind], capabilities=["directory_v1", "github_v1"])
        self.assertEqual(answer.status_code, 200, answer.content)
        return answer.json()["job"]

    def prepared(self, state="match", *, corroborated=False, pictures=True, existing=False):
        site = self.connected()
        job = self.claim()
        plan = job["request"]["directory_v1"]
        self.assertEqual(plan["targetRevision"], authority.revision(site))
        self.assertEqual(plan["action"], "prepare")
        self.assertNotIn("token", self.worker.post(f"{job['id']}/token/", write=True).json())
        with self.github:
            self.assertIn("token", self.worker.post(f"{job['id']}/token/", write=False).json())
        observed = {"repositoryId": plan["repositoryId"], "branch": plan["branch"], "folder": ""}
        facts = {"address": plan["requested"], "articles_at": "/notes", "host": "vercel", "build": {"home": "/"},
                 "destination": {**observed, "repository_id": plan["repositoryId"], "repository": site.github_repo,
                                 "build_folder": "", "base_path": "/", "host": "vercel", "online_branch": plan["branch"],
                                 "source": plan["requested"], "redirects": [], "job_id": job["id"], "attempt": 1, "commit": "c0", "requested": plan["requested"],
                                 "resolved": plan["requested"], "target_revision": plan["targetRevision"]},
                 "comparison": {"state": state, "target_revision": plan["targetRevision"], "checked_at": timezone.now().isoformat(),
                                "reason": {"match": "matching_content", "differs": "different_content", "unknown": "short_page"}[state],
                                "deployment": {**observed, "source": "github_deployment", "verified": corroborated, "url": plan["requested"]}}}
        self.enterContext(patch("website_adapter.files.to_open", return_value="https://preview.example/notes.jpg"))
        row = change("setup")
        row["made"]["addresses"] = ["/notes"]
        result = {"articles_at": "/notes", "had_articles": existing,
                  "pictures": [{"page": "/notes", "width": "phone",
                                "address": f"website-adapter/{site.pk}/{job['id']}/articles-phone.jpg"}] if pictures else []}
        response = self.worker.finish(job, "done", setup={"facts": facts, "method": {"format": "mlai-method-1"},
                                                           "prepared_commit": "c0"}, changes=[row], result=result)
        self.assertEqual(response.status_code, 200, response.content)
        return str(WebsiteChange.objects.get().pk)

    def test_draft_return_is_read_only_and_scoped_to_the_selected_startup(self):
        from founder_articles.models import Article

        article = Article.objects.create(organization=self.company.organization, document={"title": "The best garden"})
        other = Article.objects.create(organization=startup(founder()).organization, document={"title": "Private"})
        def intent(key):
            response = self.app.http.get("/api/v1/my-startup/website", {
                "company_id": self.company.pk, "github": 1, "article": key})
            return response.json()["githubAccess"]["returnIntent"]
        self.assertEqual(intent(article.pk), {"kind": "article", "articleId": str(article.pk), "title": "The best garden"})
        for key in (other.pk, "bad", uuid4()):
            self.assertEqual(intent(key), {"kind": "website", "unavailable": True})
        self.assertFalse(WebsiteJob.objects.exists())
        self.assertFalse(trips.current(self.company.organization, self.user))

    def test_no_current_listing_review_means_no_release(self):
        page = self.prepared(pictures=False)
        answer = self.read()
        self.assertEqual(answer["pageStatus"]["state"], "preview_unavailable")
        self.assertEqual(answer["pageStatus"], self.app.see()["pageStatus"])
        self.assertFalse(answer["githubAccess"]["canPublish"])
        release = self.app.press(page=page, directoryRevision=answer["pageStatus"]["revision"])
        self.assertEqual((release.status_code, release.json()["code"]), (409, "preview_unavailable"))
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_sample_or_another_site_never_proves_the_listing(self):
        page = self.prepared()
        job = WebsiteJob.objects.get()
        for data in ({"page": "/"}, {"page": "/notes/sample"}, {"address": "website-adapter/elsewhere/articles-phone.jpg"}):
            result = {**job.result, "pictures": [{**job.result["pictures"][0], **data}]}
            WebsiteJob.objects.update(result=result)
            current = self.read()["pageStatus"]
            self.assertEqual(current["state"], "preview_unavailable")
            self.assertEqual(self.app.press(page=page, directoryRevision=current["revision"]).status_code, 409)

    def test_listing_must_still_be_openable_at_release(self):
        page = self.prepared()
        revision = self.read()["pageStatus"]["revision"]
        with patch("website_adapter.files.to_open", return_value=""):
            for answer in (self.read(), self.app.see()):
                self.assertEqual(answer["pageStatus"]["state"], "preview_unavailable")
            self.assertEqual(self.app.press(page=page, directoryRevision=revision).status_code, 409)
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_reviewed_page_binding_and_publication_status_across_reads(self):
        from community_chat.startups.website_connections import website_connection_sources

        page = self.prepared()
        def verify(state):
            screen = self.read()
            published = self.app.see()
            connections = next(s for s in website_connection_sources(self.user, self.company) if s["key"] == "github")
            shown = screen["pageStatus"]
            self.assertEqual(shown["state"], state)
            self.assertEqual(shown, published["pageStatus"])
            self.assertEqual(shown, connections["pageStatus"])
            self.assertEqual(shown["url"], "https://banksia.example/notes")
            self.assertEqual((page, page), (shown["id"], published["articlesPage"]["id"]))
            return shown

        status = verify("private")
        self.assertTrue(status["canPublish"])
        self.assertEqual(self.read()["githubAccess"]["automaticMatch"], "github_pages")
        self.assertEqual(self.app.see()["articlesPage"]["button"]["text"], "Publish page only")
        self.assertEqual(self.app.press(page=str(uuid4()), directoryRevision=status["revision"]).status_code, 409)
        for _ in range(2):
            self.assertEqual(self.app.press(page=page, directoryRevision=status["revision"]).status_code, 202)
        self.assertEqual(WebsiteJob.objects.filter(kind="publish").count(), 1)
        self.assertFalse(verify("queued")["canPublish"])
        job = WebsiteJob.objects.get(kind="publish")
        url = "https://github.com/ada/site/pull/2"
        WebsiteJob.objects.filter(pk=job.pk).update(state="needs_founder", problem="needs_review_on_github", link=url)
        self.assertEqual(verify("github_review")["link"], url)
        WebsiteChange.objects.update(state="live", landed={"address": status["url"]})
        WebsiteJob.objects.filter(pk=job.pk).update(problem="press_publish_at_host", link="")
        verify("hosting")
        WebsiteJob.objects.filter(pk=job.pk).update(state="done", problem="")
        verify("unverified")
        WebsiteChange.objects.update(landed={"address": status["url"] + "-sibling", "seen_live_at": timezone.now().isoformat()})
        verify("unverified")
        WebsiteChange.objects.update(landed={"address": status["url"], "seen_live_at": timezone.now().isoformat()})
        verify("live")
        WebsiteConnection.objects.update(state="revoked")
        self.assertFalse(verify("live")["canPublish"])
        access = self.read()["githubAccess"]
        self.assertFalse(access["canRefresh"])
        self.assertEqual(access["action"], "reconnect_github")

    def test_same_id_different_files_invalidates_pending_publication(self):
        page = self.prepared()
        revision = self.read()["pageStatus"]["revision"]
        self.assertEqual(self.app.press(page=page, directoryRevision=revision).status_code, 202)
        row = WebsiteChange.objects.get(pk=page)
        WebsiteChange.objects.update(made={**row.made, "digest": "different"})
        self.assertIsNone(queue.claim("late", ["publish"], capabilities=["github_v1", "directory_v1"]))
        self.assertFalse(self.read()["pageStatus"]["canPublish"])

    def test_newer_setup_row_supersedes_the_reviewed_one(self):
        page = self.prepared()
        revision = self.read()["pageStatus"]["revision"]
        self.assertEqual(self.app.press(page=page, directoryRevision=revision).status_code, 202)
        row = WebsiteChange.objects.get()
        WebsiteChange.objects.create(connection=row.connection, number=row.number + 1, kind="setup", made=row.made)
        self.assertIsNone(queue.claim("late", ["publish"], capabilities=["github_v1", "directory_v1"]))
        self.assertEqual(WebsiteJob.objects.get(kind="publish").state, "cancelled")

    def test_existing_list_does_not_offer_a_duplicate_page(self):
        page = self.prepared(existing=True)
        status = self.read()["pageStatus"]
        self.assertEqual((status["state"], status["includesPage"]), ("existing", False))
        self.assertEqual(self.app.see()["articlesPage"]["button"]["does"], "link")
        self.assertEqual(self.app.press(page=page, directoryRevision=status["revision"]).status_code, 409)
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_expired_saved_grant_requires_new_sign_in_before_releasing(self):
        page = self.prepared()
        revision = self.read()["pageStatus"]["revision"]
        GitHubInstallation.objects.filter(user=self.user).update(github_token_expires_at=timezone.now(), github_refresh_token_encrypted=None)
        access = self.read()["githubAccess"]
        self.assertEqual(access["action"], "reconnect_github")
        self.assertFalse(access["canPublish"] or access["canRefresh"])
        self.assertEqual(self.app.press(page=page, directoryRevision=revision).status_code, 409)
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_a_sign_in_that_ended_renews_itself_and_nobody_has_to_reconnect(self):
        """GitHub ends one after eight hours. The founder who came back the next day had to reconnect, and their page was made from
        the start each time."""
        page = self.prepared()
        revision = self.read()["pageStatus"]["revision"]
        GitHubInstallation.objects.filter(user=self.user).update(github_token_expires_at=timezone.now())
        access = self.read()["githubAccess"]
        self.assertEqual((access["action"], access["canPublish"]), ("open_directory", True))
        self.assertEqual(self.app.press(page=page, directoryRevision=revision).status_code, 202)
        job = self.claim("publish")
        revisions = {"target_revision": access["targetRevision"], "directory_revision": revision}
        with self.github:
            for _ in range(2):
                self.assertIn("token", self.worker.post(f"{job['id']}/token/", write=True, **revisions).json())
        self.assertEqual(self.github.renewals, 1, "once is enough for another eight hours")
        row = GitHubInstallation.objects.get(user=self.user)
        self.assertEqual((row.github_user_token_encrypted, row.github_refresh_token_encrypted), ("of-the-founder", "again-1"))
        self.assertGreater(row.github_token_expires_at, timezone.now() + timedelta(hours=7))

    def test_when_github_does_not_renew_it_the_founder_signs_in_again(self):
        page = self.prepared()
        revision = self.read()["pageStatus"]["revision"]
        rows = GitHubInstallation.objects.filter(user=self.user)
        rows.update(github_token_expires_at=timezone.now())
        self.assertEqual(self.app.press(page=page, directoryRevision=revision).status_code, 202)
        job = self.claim("publish")
        revisions = {"target_revision": self.read()["githubAccess"]["targetRevision"], "directory_revision": revision}
        with self.github:
            self.github.away = True
            self.assertNotEqual(self.worker.post(f"{job['id']}/token/", write=True, **revisions).status_code, 200, "GitHub is away: later")
            self.assertEqual(rows.get().github_refresh_token_encrypted, "again-0")
            self.github.away, self.github.renewals = False, 1                   # Somebody else used this one up.
            answer = self.worker.post(f"{job['id']}/token/", write=True, **revisions).json()
        self.assertEqual(answer["problem"], "reconnect_github")
        self.assertIsNone(rows.get().github_refresh_token_encrypted)
        self.assertEqual(self.read()["githubAccess"]["action"], "reconnect_github")

    def _release_article(self, *, existing):
        from founder_articles.models import Article
        from founder_articles import publishing as written

        page = self.prepared(existing=existing)
        article = Article.objects.create(organization=self.company.organization, document={"title": "Winter"})
        article.version = "v1"
        package = {"format": "mlai-article-2", "article_id": str(article.pk), "version": "v1", "title": "Winter"}
        for field, value in (("version", "v1"), ("not_ready", ""), ("package_of", package), ("reviewed", True)):
            self.enterContext(patch.object(written, field, return_value=value))
        WebsiteChange.objects.create(connection=self.connection, number=2, kind="article", article_id=str(article.pk),
                                     article_version="v1", checked={"passed": True}, made={"addresses": ["/notes/winter"]})
        screen = self.app.see()
        release = screen["articles"][str(article.pk)]
        self.assertEqual(release["url"], "https://banksia.example/notes/winter")
        self.assertEqual(release["button"]["text"], "Publish article" if existing else "Publish article and page")
        revision = screen["pageStatus"]["revision"]
        for wrong, rev in (("", revision), (str(uuid4()), revision), (page, "superseded")):
            self.assertEqual(self.app.press(article, page=wrong, directoryRevision=rev).status_code, 409)
        answer = self.app.press(article, page=page, directoryRevision=revision)
        self.assertEqual(answer.status_code, 202, answer.content)
        request = self.claim("publish")["request"]
        self.assertEqual(request["reviewed_page"]["id"], page)
        self.assertEqual(request["reviewed_page"]["new"], not existing)
        self.assertEqual(request["articles"][0]["article_id"], str(article.pk))

    def test_first_release_includes_the_reviewed_page(self):
        self._release_article(existing=False)

    def test_release_to_an_existing_list_requires_the_reviewed_page(self):
        self._release_article(existing=True)

    def test_real_worker_stops_do_not_offer_endless_progress(self):
        self.connected()
        job = self.claim()
        self.assertEqual(self.worker.finish(job, "needs_founder", problem="needs_setting").status_code, 200)
        for problem, state in (("needs_setting", "needs_founder"), ("host_takes_nothing", "done"), ("outside_system", "done")):
            WebsiteJob.objects.update(state=state, problem=problem)
            answer = self.read()
            access = answer["githubAccess"]
            self.assertEqual((access["problem"], access["actor"], access["action"]), (problem, "developer", None))
            self.assertIsNone(answer["button"])

    def test_weak_single_match_needs_explicit_choice_and_a_fresh_revision(self):
        self.github.repository("ada/banksia")
        self.assertEqual(self.app.connect(self.github), "multiple_repos")
        self.assertFalse(WebsiteJob.objects.exists())
        self.assertEqual(self.read()["githubAccess"]["action"], "select")
        with self.github:
            answer = self.app.http.get("/api/v1/my-startup/website/repositories", {
                "company_id": self.company.pk, "github": 1}).json()
            self.assertTrue(answer["inventory"]["complete"])
            selected = self.envelope("select", candidateId=answer["inventory"]["items"][0]["candidateId"], folder=None)
            for wrong, code in (({"publicUrl": "ftp://site.example"}, 400), ({"branch": "bad..name"}, 400),
                                ({"folder": "../other"}, 400), ({"expectedTargetRevision": "superseded"}, 409)):
                self.assertEqual(self.app.say(**{**selected, **wrong}).status_code, code)
                self.assertFalse(WebsiteConnection.objects.exists())
            self.assertEqual(self.app.say(**selected).status_code, 202)
            self.assertEqual(self.app.say(**selected).status_code, 200)
            self.assertEqual(self.app.say(**{**selected, "folder": "different"}).status_code, 409)
        self.assertEqual(self.jobs(), [("connect", "queued")])

    def test_transition_log_excludes_raw_attempts_and_provider_data(self):
        from ..connection_events import record

        with self.assertLogs("website_adapter.github", "INFO") as events, self.captureOnCommitCallbacks(execute=True):
            record("start", organization="private-company", user="private-actor", attempt="private-ticket",
                   target="private-destination", outcome="new", platform="https://private.example")
            record("return", organization=1, outcome="private-ticket")
        self.assertEqual(len(events.output), 1)
        self.assertIn("step=start outcome=new", events.output[0])
        self.assertNotIn("private", events.output[0])

    def test_rejected_command_never_falls_back_to_retry(self):
        self.connected()
        for data in ({"version": 2}, {"version": True}, {"action": "mystery"}, {"unrelated": True},
                     self.envelope("correct"), self.envelope("correct", branch="", folder=""),
                     self.envelope("stop_waiting", extra=True)):
            self.assertEqual(self.app.say(**data).status_code, 400)
        self.assertEqual(self.app.say().status_code, 409)
        self.assertEqual(self.jobs(), [("connect", "queued")])
        self.assertNotIn("githubAccess", self.app.website())

    def test_company_save_preserves_the_public_path_without_changing_ownership(self):
        for raw in ("https://banksia.example/shop/", "banksia.example"):
            response = self.app.http.post("/api/v1/my-startup/founder-tools/companies",
                                          {"companyId": str(self.company.pk), "domain": raw, "name": self.company.name},
                                          format="json")
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(self.read()["githubAccess"]["publicUrl"], "https://banksia.example/shop")
            self.company.refresh_from_db()
            self.assertEqual(self.company.domain, "banksia.example")

    def test_full_address_correction_discards_late_private_results(self):
        config, _ = OrganizationContentConfig.objects.get_or_create(organization=self.company.organization)
        url = "https://banksia.example/shop"
        config.pillar_strategy = {PROFILE_KEY: {"publicUrl": url, "websiteRevision": 1}}
        config.save(update_fields=["pillar_strategy"])
        self.assertEqual(self.read()["githubAccess"]["publicUrl"], url)
        self.github.site(homepage=url)
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual(self.connection.site_url, url)
        old = self.claim()
        command = self.envelope("correct", folder="", branch="production", publicUrl="https://banksia.example/other")
        response = self.app.say(**command)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertFalse(self.worker.beat(old, setup={"facts": {"host": "stale"}}).json()["go_on"])
        self.worker.finish(old, "done", setup={"facts": {"address": "https://other.example"}, "method": {"ok": True}})
        new = self.claim()
        self.assertNotEqual(new["id"], old["id"])
        self.assertEqual(new["request"]["directory_v1"]["folder"], "")
        self.assertEqual(new["website"]["branch"], "production")
        self.assertEqual(new["website"]["typed"], "https://banksia.example/other")
        self.assertEqual(authority.public_url(self.company.organization), url)
        self.assertEqual(self.setup.facts, {})

    def test_wrong_site_blocks_dashboard_publish_and_manual_override(self):
        page = self.prepared("differs", corroborated=True)
        answer = self.read()
        self.assertEqual(answer["githubAccess"]["action"], "correct")
        self.assertEqual(answer["state"], "needs_you")
        self.assertIsNone(answer["found"])
        home = shown_home.read(self.company.organization, self.user, may=True, began=True)
        self.assertIn("different websites", home.card.body)
        from community_chat.startups.website_connections import website_connection_sources
        source = next(row for row in website_connection_sources(self.user, self.company) if row["key"] == "github")
        self.assertEqual(source["status"], "needs_action")
        self.assertIn("different websites", source["warning"])
        self.assertEqual(self.app.see()["website"]["state"], "needs_you")
        rev = answer["directory"]["revision"]
        self.assertEqual(self.app.say(**self.envelope("confirm_destination", directoryRevision=rev)).status_code, 409)
        self.assertEqual(self.app.press(page=page, directoryRevision=rev).status_code, 409)
        self.assertFalse(WebsiteJob.objects.filter(kind="publish").exists())

    def test_only_independently_mapped_unknown_can_be_confirmed(self):
        self.prepared("unknown", corroborated=True)
        before = self.read()
        self.assertTrue(before["githubAccess"]["canConfirm"])
        self.assertEqual(self.app.say(**self.envelope("confirm_destination", directoryRevision="stale")).status_code, 409)
        response = self.app.say(**self.envelope("confirm_destination", directoryRevision=before["directory"]["revision"]))
        self.assertEqual(response.status_code, 202, response.content)
        self.assertTrue(response.json()["directory"]["confirmed"])
        self.assertEqual(response.json()["githubAccess"]["action"], "open_directory")
        self.assertNotIn(destination.PRIVATE, queue._setup(self.setup)["facts"])
        setup = self.setup
        setup.prepared_commit = "c1"
        setup.save()
        self.assertEqual(self.read()["githubAccess"]["action"], "open_directory", "an article of theirs makes a new commit, and it is still their website")

    def test_correct_target_needed_at_press_claim_and_each_write(self):
        page = self.prepared()
        answer = self.read()
        self.assertEqual(answer["githubAccess"]["action"], "open_directory")
        rev = self.app.see()["directoryRevision"]
        for missing in ({}, {"directoryRevision": "stale"}):
            self.assertEqual(self.app.press(page=page, **missing).status_code, 409)
        accepted = self.app.press(page=page, directoryRevision=rev)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        job = self.claim("publish")
        url = f"{job['id']}/token/"
        revisions = {"target_revision": answer["githubAccess"]["targetRevision"], "directory_revision": rev}
        with self.github:
            self.assertNotIn("token", self.worker.post(url, write=True).json())
            self.assertIn("token", self.worker.post(url, write=True, **revisions).json())
            self.github.repositories[0]["permissions"]["push"] = False
            self.assertNotIn("token", self.worker.post(url, write=True, **revisions).json())
            self.github.repositories[0]["permissions"]["push"] = True
            WebsiteJob.objects.filter(pk=job["id"]).update(lease_until=timezone.now() - timedelta(seconds=5))
            self.assertNotEqual(self.worker.post(url, write=True, **revisions).status_code, 200)

    def test_changed_build_redirect_or_unverified_deployment_cannot_unlock(self):
        self.prepared("unknown", corroborated=True)
        record = self.setup
        original = record.facts["destination"]
        for field, changed in (("host", "elsewhere"), ("build_folder", "sibling"), ("online_branch", "test"),
                               ("base_path", "/store"), ("redirects", ["https://other.example"]),
                               ("repositoryId", "500"), ("resolved", "https://other.example")):
            with self.subTest(field=field):
                record.facts["destination"] = {**original, field: changed}
                self.assertFalse(destination.review(self.connection, record)["canConfirm"])
        record.facts["destination"] = original
        record.facts["comparison"]["checked_at"] = (timezone.now() - timedelta(days=2)).isoformat()
        self.assertFalse(destination.review(self.connection, record)["canConfirm"])

    def test_profile_move_requires_an_explicit_address_review(self):
        self.prepared()
        url = "https://banksia.example/shop"
        response = self.app.http.post("/api/v1/my-startup/founder-tools/companies",
                                      {"companyId": str(self.company.pk), "domain": url, "name": self.company.name}, format="json")
        self.assertEqual(response.status_code, 200, response.content)
        result = self.read()
        self.assertEqual(result["githubAccess"]["action"], "correct")
        self.assertEqual(result["githubAccess"]["publicUrl"], url)
        self.assertEqual(result["directory"]["comparison"]["reason"], "address_changed")
        self.assertEqual(self.app.say(**self.envelope("recheck")).status_code, 409)
        self.assertEqual(self.app.say(**self.envelope("correct", publicUrl=url)).status_code, 202)
        self.assertEqual(self.claim()["website"]["typed"], url)

    def test_read_only_responses_do_not_include_private_previews_or_repository(self):
        self.prepared()
        with patch.object(authority, "may_manage", return_value=False):
            for result in (self.read(), self.app.website()):
                self.assertIsNone(result["website"])
                self.assertIsNone(result["found"])
                self.assertNotIn("directory", result)
                self.assertNotIn(self.connection.github_repo, str(result))
                self.assertFalse(result["canChange"])

    def test_branch_discovery_cannot_override_the_selected_target(self):
        site = self.connected()
        job = self.claim()
        self.worker.beat(job, setup={"branch": "unrequested"})
        self.assertEqual(self.connection.branch, site.branch)
        self.worker.finish(job, "done", setup={"branch": "unrequested"})
        self.assertEqual(self.connection.branch, site.branch)

    def test_old_receipt_does_not_authorise_a_new_address(self):
        page = self.prepared()
        revision = self.app.see()["directoryRevision"]
        self.assertEqual(self.app.press(page=page, directoryRevision=revision).status_code, 202)
        WebsiteConnection.objects.update(site_url="https://banksia.example/moved")
        self.assertIsNone(queue.claim("late", ["publish"], capabilities=["directory_v1", "github_v1"]))
        self.assertEqual(WebsiteJob.objects.get(kind="publish").state, "cancelled")

    def test_withdrawn_authority_and_manual_pause_are_not_reopened_by_webhook(self):
        self.connected()
        WebsiteConnection.objects.update(state="paused")
        granted.taken_away(WebsiteConnection.objects.all())
        granted._given_back(WebsiteConnection.objects.all())
        self.assertEqual(self.connection.state, "revoked")
        self.assertEqual(self.app.connect(self.github), "connected")
        self.assertEqual(self.connection.state, "paused")

    def test_actor_attempt_and_private_grant_end_on_shared_removal(self):
        membership.activate_new_company(self.company, self.user)
        self.connected()
        other = founder()
        membership.admit(self.company, other, source="creation", actor=self.user)
        other_app = App(other, self.company)
        self.assertIsNone(self.read(other_app)["githubAccess"]["attemptId"])
        self.assertTrue(trips.current(self.company.organization, self.user))
        membership.remove(self.company, self.company.memberships.get(user=self.user), actor=other, now=timezone.now())
        self.assertEqual((self.connection.state, self.connection.installation_id), ("revoked", ""))
        self.assertFalse(trips.current(self.company.organization, self.user))
        self.assertEqual(self.read(other_app)["githubAccess"]["action"], "reconnect_github")

    def test_rollback_holds_a_ready_release_without_losing_the_job(self):
        page = self.prepared()
        rev = self.app.see()["directoryRevision"]
        self.assertEqual(self.app.press(page=page, directoryRevision=rev).status_code, 202)
        with override_settings(WEBSITE_GITHUB_CONNECTION_V1=False):
            self.assertEqual(self.app.press(page=page, directoryRevision=rev).status_code, 409)
            self.assertIsNone(queue.claim("during-rollback", ["publish"], capabilities=["directory_v1", "github_v1"]))
            self.assertEqual(WebsiteJob.objects.get(kind="publish").state, "queued")
        self.assertIsNotNone(self.claim("publish"))

    def test_legacy_manager_deactivated_during_a_provider_read_cannot_bind(self):
        stale = self.user
        self.assertTrue(authority.may_manage(self.company.organization, stale, self.company.pk))
        type(stale).objects.filter(pk=stale.pk).update(is_active=False)
        self.assertTrue(stale.is_active, "simulate the user object loaded before provider checks")
        self.assertFalse(authority.may_manage(self.company.organization, stale, self.company.pk))

    def test_account_merge_does_not_transfer_the_previous_github_grant(self):
        membership.activate_new_company(self.company, self.user)
        self.connected()
        target = founder("other")
        self.assertTrue(trips.current(self.company.organization, self.user))
        membership.merge_account_memberships(self.user, target, actor=target)
        self.assertTrue(membership.has_membership(target, self.company))
        self.assertEqual((self.connection.state, self.connection.installation_id), ("revoked", ""))
        self.assertFalse(trips.current(self.company.organization, target))
        self.assertEqual(self.read(App(target, self.company))["githubAccess"]["action"], "reconnect_github")
        self.assertIsNone(queue.claim("after-merge", ["connect"], capabilities=["directory_v1", "github_v1"]))

    def test_flag_rollback_keeps_protection_and_withdrawal(self):
        page = self.prepared("unknown")
        with override_settings(WEBSITE_GITHUB_CONNECTION_V1=False):
            self.assertEqual(self.read()["githubAccess"]["phase"], "read_only")
            self.assertEqual(self.app.press(page=page).status_code, 409)
            self.assertEqual(self.app.say(**self.envelope("recheck")).status_code, 409)
            self.assertIsInstance(self.app.leaving(), dict)


@override_settings(**ON, WEBSITE_GITHUB_CONNECTION_V1=True)
class CompetingSites(TransactionTestCase):
    """Take the actual transaction path after both managers have passed provider checks."""

    def test_concurrent_retries_share_one_receipt_per_manager(self):
        ada, bea = founder("ada"), founder("bea")
        company = startup(ada)
        membership.activate_new_company(company, ada)
        membership.admit(company, bea, source="creation", actor=ada)
        org = company.organization
        data = {"version": 1, "requestId": uuid4().hex, "expectedTargetRevision": authority.target_revision(org)}
        first, second = [trips.start(org, user, company.pk, "private-session", data, deliberate=True)
                         for user in (ada, bea)]
        body = {**data, "requestId": uuid4().hex, "action": "stop_waiting", "attemptId": first["attempt_id"]}
        entered, resume = Event(), Event()
        stop = trips.stop

        def pause(*args):
            entered.set()
            self.assertTrue(resume.wait(timeout=10))
            stop(*args)

        def submit():
            try:
                return github_actions.command(org, ada, company.pk, body)
            finally:
                database.close()

        with patch.object(trips, "stop", side_effect=pause) as calls, ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(submit)
            try:
                self.assertTrue(entered.wait(timeout=10))
                for request in (body, {**body, "action": "refresh_access"}):
                    with self.assertRaises(connecting.CantConnect) as error:
                        github_actions.command(org, ada, company.pk, request)
                    self.assertEqual(error.exception.status, 409)
            finally:
                resume.set()
            self.assertEqual(pending.result(timeout=10), 202)
            self.assertEqual(github_actions.command(org, ada, company.pk, body), 200)
            calls.assert_called_once()
        other = {**body, "attemptId": second["attempt_id"]}
        self.assertEqual(github_actions.command(org, bea, company.pk, other), 202)
        self.assertFalse(WebsiteJob.objects.exists())

    @skipUnless(database.vendor == "postgresql", "Needs PostgreSQL row locks")
    def test_revocation_waits_for_startup_before_locking_any_shared_project(self):
        first = website(founder("ada"))
        second = website(founder("bea"), repository_id=43, github_repo="bea/web")
        started = Queue()

        def revoke():
            try:
                with database.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    started.put(cursor.fetchone()[0])
                granted.heard_from_github("installation", {"action": "suspend", "installation": {"id": 123}})
            finally:
                database.close()

        with ThreadPoolExecutor(max_workers=1) as threads:
            # Simulate a manager already changing one of two affected startups.
            with trips.locked(second.organization), database.cursor() as cursor:
                pending = threads.submit(revoke)
                pid = started.get(timeout=10)
                until = monotonic() + 10
                while not pending.done():
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break
                    self.assertLess(monotonic(), until, "GitHub did not wait for the startup")
                    sleep(0.01)
                else:
                    pending.result()
                    self.fail("Revocation ran past a manager changing the connection")
                # A connection-first webhook would block these locks and deadlock the manager.
                sites = WebsiteConnection.objects.select_for_update(nowait=True).filter(pk__in=[first.pk, second.pk])
                self.assertEqual(len(list(sites)), 2)
            pending.result(timeout=10)
        self.assertEqual(WebsiteConnection.objects.filter(state="revoked").count(), 2)

    def test_two_startups_cannot_claim_the_same_project_concurrently(self):
        self._compete(replace=False)

    def test_losing_a_concurrent_claim_preserves_the_previous_site(self):
        self._compete(replace=True)

    def _compete(self, *, replace):
        ready = Barrier(2, timeout=20)
        users = [founder("ada"), founder("bea")]
        if replace:
            prior = [website(user, repository_id=100 + i, github_repo=f"private-{i}/previous")
                     for i, user in enumerate(users)]
            companies = [site.organization.founder_companies.get() for site in prior]
        else:
            companies = [startup(user, f"site-{user.pk}.example") for user in users]
        GitHubInstallation.objects.filter(user__in=users).update(github_user_token_encrypted="of-the-founder")
        configs = [OrganizationContentConfig.objects.get_or_create(organization=c.organization)[0] for c in companies]

        def bind(index):
            config, user, company = configs[index], users[index], companies[index]
            grant = GitHubInstallation.objects.get(user=user)
            candidate = {"id": 12345, "full_name": "shared/site", "default_branch": "main",
                         "githubUserId": str(user.pk), "login": grant.github_user_name}
            try:
                repositories.take(config, user, candidate, "123", company_id=company.pk,
                                  observed={}, grant=(grant.pk, grant.updated_at),
                                  expected_revision=authority.target_revision(company.organization))
                return "connected"
            except connecting.Taken as error:
                self.assertEqual(error.words, connecting.Taken.WORDS)
                return "taken"
            finally:
                database.close()

        with patch.object(repositories.access, "check_write_scope"), patch.object(
                repositories.access, "key_for", side_effect=lambda *args, **kw: ready.wait()):
            with ThreadPoolExecutor(max_workers=2) as threads:
                outcomes = list(threads.map(bind, (0, 1)))
        self.assertCountEqual(outcomes, ["connected", "taken"])
        if replace:
            loser = outcomes.index("taken")
            configs[loser].refresh_from_db()
            self.assertEqual(configs[loser].website_connection_id, prior[loser].pk)
            self.assertEqual(configs[loser].website_connection.state, "connected")
            self.assertEqual(configs[loser].github_repo, prior[loser].github_repo)
        self.assertEqual(WebsiteConnection.objects.filter(repository_id=12345).count(), 1)
        self.assertEqual(WebsiteJob.objects.filter(kind="connect").count(), 1)
