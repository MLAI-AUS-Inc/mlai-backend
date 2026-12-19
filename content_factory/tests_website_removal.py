"""Offline evidence, recovery, cross-tenant and irreversible-boundary tests for article removal."""
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from . import website_removal as removal
from . import website_removal_provider as provider
from .models import WrittenArticle
from .tests_website_connection_lifecycle import LifecycleSite
from .website_connections import contract_for, transition_connection
from .website_contract import WebsiteAuthorityError
from .website_removal_manifest import archive_records, capabilities, current_articles, validate_plan
from .website_operations import validate_operation

original_preflight = provider.preflight
BASE, HEAD, TREE = "a" * 40, "b" * 40, "c" * 40
MERGED = "e" * 40
PR = "https://github.com/banksia/website/pull/123"
PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


def worker_response(op, *, apply=False, reconcile_only=False):
    inv = op.payload["inventory"]
    result = {"base_sha": BASE, "schema_version": 3, "expected_tree_sha": TREE, "plan_digest": "1" * 64}
    if apply:
        return {**result, "status": "pr_opened", "pr_url": PR, "head_sha": HEAD, "branch": provider.proposal_branch(op)}
    all_posts = op.payload["scope"] == "all"
    routes = [{"path": path, "expected_status": status} for group, status in (("selected", 404), ("retained", 200))
              for item in inv[group] for path in item["paths"]]
    return {**result, "changes": [{"path": "owned.md", "operation": "delete"}], "preview_verified": True,
            "preview": {"desktop": PNG, "mobile": PNG}, "remove_page": all_posts,
            "verification_routes": [{"path": "/", "expected_status": 200}, *routes, {"path": "/blog", "expected_status": 404 if all_posts else 200}]}


@override_settings(ARTICLES_WEBSITE_REMOVAL_ENABLED=True, ARTICLES_WEBSITE_BULK_REMOVAL_ENABLED=True)
class RemovalTests(LifecycleSite, TestCase):
    def setUp(self):
        super().setUp()
        self.run.delete()
        self.site = self.connection
        self.org = self.built.organization
        self.company_id = self.built.company.pk
        self.article = self.post("first")
        self.draft = self.post("draft", "written")
        self.data = {**contract_for(self.site), "configuration_revision": self.site.configuration_version,
                     "company_id": str(self.company_id), "scope": "article", "article_id": str(self.article.pk)}
        self.preflight = self.enterContext(patch.object(provider, "preflight", return_value=({"sha": BASE}, True)))
        self.verify = self.enterContext(patch.object(provider, "verify_actor"))
        self.worker = self.enterContext(patch.object(provider, "worker_request", side_effect=worker_response))

    def post(self, slug, status="live"):
        removal.ContentFactoryRun.objects.create(run_id=slug + "-run", organization=self.org,
            domain=self.org.domain, workflow="confirmed_topic", status="completed",
            result={"delivery_package": {"title": slug, "slug": slug}})
        return WrittenArticle.objects.create(organization=self.org, slug=slug, title=slug,
            publish_status=status, live_url="https://carry.example.test/blog/" + slug if status == "live" else "",
            source_run_id=slug + "-run", content_path=f"blog/{slug}.md")

    def request(self, scope="article", **extra):
        body = {**self.data, "scope": scope, **extra}
        if scope == "all":
            body.pop("article_id")
        self.body = body
        return removal.plan(self.config, self.owner, self.company_id, body)

    def advance(self, op):
        op.next_attempt_at = timezone.now()
        op.save(update_fields=["next_attempt_at"])
        self.assertTrue(removal.recheck(op.pk))
        op.refresh_from_db()
        return op

    def reviewed(self, scope="article"):
        op = self.advance(self.request(scope))
        self.assertEqual(op.state, "review_required", op.receipt)
        self.acceptance = {**self.body, "confirmed": True, "operation_id": str(op.pk),
                           "proposal_digest": op.payload["review_digest"]}
        return op

    def accept(self, **extra):
        return removal.apply(self.config, self.owner, self.company_id, {**self.acceptance, **extra})

    def proposed(self, scope="article"):
        self.reviewed(scope)
        return self.advance(self.accept())

    def test_single_last_article_survives_as_private_copy_and_keeps_website(self):
        op = self.proposed()
        self.assertEqual(op.state, "awaiting_merge", op.receipt)
        self.assertEqual(self.accept().pk, op.pk)
        self.assertEqual(self.worker.call_count, 2)
        with patch.object(provider, "observe", return_value=("completed", {"sha": MERGED}, 0)):
            self.advance(op)
        self.assertEqual(op.state, "completed", op.receipt)
        self.assertEqual(list(current_articles(self.org)), [self.draft])
        self.assertEqual(archive_records(self.org)[str(self.article.pk)]["title"], "first")
        self.assertEqual(self.org.written_articles.count(), 2)
        self.site.refresh_from_db()
        self.assertEqual(self.site.state, "connected")
        self.assertEqual(capabilities(self.config)["archivedCount"], 1)
        self.assertNotIn("preview", op.payload["plan"])

    def test_bulk_waits_for_verified_outcome_before_disconnecting(self):
        self.post("second")
        op = self.proposed("all")
        self.assertEqual(op.state, "awaiting_merge", op.receipt)
        with patch.object(provider, "observe", side_effect=[
                ("deploying", {"sha": MERGED}, 1), ("completed", {"sha": MERGED}, 0)]):
            self.advance(op)
            self.assertEqual(op.receipt["remaining"], 1)
            self.site.refresh_from_db()
            self.assertEqual(self.site.state, "connected")
            self.assertFalse(archive_records(self.org))
            self.advance(op)
        self.assertEqual(op.state, "completed", op.receipt)
        self.site.refresh_from_db()
        self.assertEqual(self.site.state, "disconnected")
        self.assertTrue(removal.public_record(op)["disconnectPending"])
        self.assertIn("pending", removal.public_record(op)["message"])
        self.site.operations.filter(pk=op.payload["disconnect_id"]).update(state="completed")
        self.assertFalse(removal.public_record(op)["disconnectPending"])
        self.assertIn("disconnected", removal.public_record(op)["message"])
        self.assertEqual(self.accept().pk, op.pk)
        self.assertEqual(len(archive_records(self.org)), 2)
        self.assertEqual(list(current_articles(self.org)), [self.draft])

    def test_explicit_approval_required_and_identity_bound(self):
        op = self.reviewed()
        for body in ({"confirmed": "true"}, {"scope": "all"}, {"proposal_digest": "edited"},
                     {"article_id": str(uuid4())}, {"connection_generation": op.generation + 1}):
            with self.subTest(body=body), self.assertRaises(WebsiteAuthorityError):
                self.accept(**body)
        with self.assertRaises(WebsiteAuthorityError):
            removal.apply(self.config, self.owner, uuid4(), self.acceptance)
        op.payload["expires"] = 1
        op.payload["review_digest"] = removal._review_digest(op)
        op.save()
        with self.assertRaises(WebsiteAuthorityError):
            self.accept(proposal_digest=op.payload["review_digest"])
        self.worker.assert_called_once()

    def test_missing_original_record_cannot_be_claimed_as_a_saved_copy(self):
        removal.ContentFactoryRun.objects.filter(run_id=self.article.source_run_id).delete()
        self.assertEqual(self.request().state, "blocked")
        self.worker.assert_not_called()

    def test_title_change_and_changed_head_or_new_post_require_review(self):
        self.reviewed()
        self.article.title = "changed"
        self.article.save()
        with self.assertRaises(WebsiteAuthorityError):
            self.accept()
        self.reviewed("all")
        self.post("new")
        with self.assertRaises(WebsiteAuthorityError):
            self.accept()

    def test_cancel_before_submission_and_decline_after(self):
        op = self.reviewed()
        data = {"phase": "cancel", "operation_id": str(op.pk)}
        removal.change_request(self.config, self.owner, self.company_id, data)
        with self.assertRaises(WebsiteAuthorityError):
            self.accept()
        op = self.proposed()
        with self.assertRaises(WebsiteAuthorityError):
            removal.change_request(self.config, self.owner, self.company_id, dict(data, operation_id=str(op.pk)))
        with patch.object(provider, "observe", return_value=("closed", {}, None)):
            self.advance(op)
        self.assertEqual(op.state, "cancelled")
        self.assertFalse(archive_records(self.org))

    def test_unknown_apply_only_reconciles(self):
        self.reviewed()
        op = self.accept()
        self.worker.side_effect = TimeoutError()
        self.advance(op)
        self.assertEqual(op.state, "applying")
        self.worker.side_effect = worker_response
        self.advance(op)
        self.assertEqual(op.state, "awaiting_merge")
        self.assertEqual([c.kwargs.get("reconcile_only") for c in self.worker.call_args_list], [None, False, True])

    def test_rendered_proof_and_kept_and_removed_paths_required(self):
        self.post("retained")
        op = self.request()
        result = worker_response(op)
        for bad in ({"changes": []}, {"preview": {}}, {"remove_page": True}, {"verification_routes": []},
                    {"preview_verified": False}, {"conflicts": ["modified"]},
                    {"verification_routes": result["verification_routes"][1:]}):
            with self.subTest(bad=bad), self.assertRaises((WebsiteAuthorityError, KeyError)):
                validate_plan({**result, **bad}, op.payload["inventory"], "article")

    def test_disconnected_requires_removal_only_access(self):
        self.site.state = "disconnected"
        self.site.save()
        self.assertEqual(self.request().state, "needs_access")
        op = self.request(removal_access=True)
        self.assertEqual(op.state, "planning")
        self.site.refresh_from_db()
        self.assertEqual(self.site.state, "disconnected")

    def test_worker_authority_is_exact_and_rejects_unapproved_writes(self):
        op = self.request()
        wire = {**contract_for(self.site), **provider.worker_scope(op.payload),
                "operation_id": str(op.pk), "action": "restoration_read"}
        self.assertEqual(validate_operation(self.site, wire, restoration=True).pk, op.pk)
        for key, value in (("action", "restoration"), ("article_selection_digest", "tamper"), ("branch", "wrong")):
            with self.assertRaises(WebsiteAuthorityError):
                validate_operation(self.site, {**wire, key: value}, restoration=True)
        self.advance(op)
        with self.assertRaises(WebsiteAuthorityError):
            validate_operation(self.site, wire, restoration=True)

    def test_provider_preserves_authority_and_checks_full_manifests_over_thirty(self):
        for i in range(34):
            self.post(f"example-{i}")
        op = self.proposed("all")
        with patch.object(provider, "credential"), patch.object(provider, "_deployed", return_value=True), \
                patch.object(provider, "_verified_merge", return_value=("merged", MERGED)), \
                patch.object(provider, "_observe", return_value=True) as check:
            for expected in ("awaiting_deployment", "awaiting_deployment", "awaiting_deployment", "completed"):
                self.advance(op)
                self.assertEqual(op.state, expected)
        self.assertEqual(check.call_count, 37)

    def test_website_ready_check_rejects_empty_or_soft_error_pages(self):
        with patch("content_factory.website_live_fetch.fetch_live_route", return_value=(b"<main>Page not found</main>", {})):
            self.assertFalse(provider._observe("example.test", "/", 200, set()))

    def test_http_plan_and_read_have_no_provider_side_effect(self):
        factory = APIRequestFactory()
        api = removal.WebsiteArticleRemovalView.as_view()
        request = factory.post("/removal", {**self.data, "phase": "plan"}, format="json")
        force_authenticate(request, user=self.owner)
        response = api(request)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["removal"]["state"], "planning")
        request = factory.get("/removal", {"company_id": self.company_id})
        force_authenticate(request, user=self.owner)
        self.assertEqual(api(request).data, response.data)
        self.worker.assert_not_called()

    def test_archived_source_is_read_only_and_hidden_from_catalog(self):
        from .editorial_views import EditorialArticlesView
        from .vibe_marketing_views import control_article_run
        from .website_removal_manifest import archived_run
        op = self.proposed()
        with patch.object(provider, "observe", return_value=("completed", {"sha": MERGED}, 0)):
            self.advance(op)
        factory = APIRequestFactory()
        request = factory.get("/editorial-catalog/articles/", {"company_id": self.company_id})
        force_authenticate(request, user=self.owner)
        result = EditorialArticlesView.as_view()(request)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual([a["title"] for a in result.data["articles"]], [self.draft.title])
        self.assertTrue(archived_run(self.org.pk, self.article.source_run_id))
        self.assertFalse(archived_run(self.org.pk, self.draft.source_run_id))
        self.assertFalse(archived_run(self.org.pk + 1, self.article.source_run_id))
        source = removal.ContentFactoryRun.objects.create(run_id="stale-child", organization=self.org,
            domain=self.org.domain, workflow="publish_article", run_request={"sourceRunId": self.article.source_run_id})
        context = SimpleNamespace(organization=self.org)
        result = control_article_run(user=self.owner, context=context, run=source, action="publish-pr", data={})
        self.assertEqual(result.status_code, 409)

    def test_admission_switch_and_expiration_do_not_hide_read_only_status(self):
        op = self.reviewed()
        self.assertTrue(removal.public_record(op, user=self.owner)["canApply"])
        self.assertTrue(removal.public_record(op, user=self.owner)["canCancel"])
        with override_settings(ARTICLES_WEBSITE_REMOVAL_ENABLED=False):
            self.assertFalse(removal.public_record(op, user=self.owner)["canApply"])
            self.assertTrue(removal.public_record(op, user=self.owner)["canCancel"])
            with self.assertRaises(WebsiteAuthorityError):
                self.accept()
        op = self.advance(self.accept())
        with override_settings(ARTICLES_WEBSITE_REMOVAL_ENABLED=False):
            self.assertFalse(removal.public_record(op, user=self.owner)["canCancel"])
            with patch.object(provider, "observe", return_value=("completed", {"sha": MERGED}, 0)):
                self.advance(op)
        self.assertEqual(op.state, "completed")

    def test_canary_admits_only_the_bound_site_and_keeps_global_flags_off(self):
        with override_settings(ARTICLES_WEBSITE_REMOVAL_ENABLED=False,
                               ARTICLES_WEBSITE_BULK_REMOVAL_ENABLED=False,
                               ARTICLES_WEBSITE_REMOVAL_CANARY_CONNECTION=str(uuid4())):
            self.assertFalse(capabilities(self.config, user=self.owner)["removalEnabled"])
            with self.assertRaises(WebsiteAuthorityError):
                self.request("all")
        with override_settings(ARTICLES_WEBSITE_REMOVAL_ENABLED=False,
                               ARTICLES_WEBSITE_BULK_REMOVAL_ENABLED=False,
                               ARTICLES_WEBSITE_REMOVAL_CANARY_CONNECTION=str(self.site.pk)):
            self.assertTrue(capabilities(self.config, user=self.owner)["bulkRemovalEnabled"])
            op = self.reviewed("all")
            self.assertTrue(removal.public_record(op, user=self.owner)["canApply"])
            with override_settings(ARTICLES_WEBSITE_REMOVAL_CANARY_CONNECTION="none"):
                self.assertFalse(removal.public_record(op, user=self.owner)["canApply"])
                with self.assertRaises(WebsiteAuthorityError):
                    self.accept()
            self.assertEqual(self.advance(self.accept()).state, "awaiting_merge")

    def test_revoke_can_interrupt_pending_or_submitted_proposals(self):
        op = self.proposed()
        transition_connection(self.config, action="revoke", expected=contract_for(self.site))
        op.refresh_from_db()
        self.assertEqual(op.state, "blocked")
        self.assertTrue(op.receipt["needs_help"])
        self.assertFalse(removal.recheck(op.pk))
        self.assertFalse(archive_records(self.org))
        self.assertFalse(removal.public_record(op, user=self.owner)["canCancel"])

    def test_disconnect_expires_unapproved_review(self):
        op = self.reviewed()
        transition_connection(self.config, action="disconnect", expected=contract_for(self.site))
        op.refresh_from_db()
        self.assertEqual(op.state, "cancelled")
        self.assertNotIn("preview", op.payload["plan"])
        with self.assertRaises(WebsiteAuthorityError):
            self.accept()

    def test_lost_result_is_bounded_and_manual_check_can_only_read(self):
        self.reviewed()
        op = self.accept()
        self.worker.side_effect = TimeoutError()
        with patch("content_factory.website_live_status.raise_staff_alert") as alert:
            with self.captureOnCommitCallbacks(execute=True):
                for _ in range(8):
                    self.advance(op)
            alert.assert_called_once()
            self.assertTrue(op.receipt["needs_help"])
            self.assertNotIn("sent", op.receipt["message"])
            self.assertFalse(removal.recheck(op.pk))
            op = removal.change_request(self.config, self.owner, self.company_id,
                                        {"phase": "check", "operation_id": str(op.pk)})
            with self.captureOnCommitCallbacks(execute=True):
                self.advance(op)
            alert.assert_called_once()
        self.assertEqual(sum(c.kwargs.get("reconcile_only") is False for c in self.worker.call_args_list), 1)
        self.assertFalse(archive_records(self.org))

    def test_crashes_without_settlement_do_not_loop(self):
        op = self.request()
        for _ in range(3):
            op.next_attempt_at = timezone.now()
            op.save(update_fields=["next_attempt_at"])
            self.assertIsNotNone(removal._claim(op.pk))
            op.refresh_from_db()
        op.next_attempt_at = timezone.now()
        op.save(update_fields=["next_attempt_at"])
        self.assertIsNone(removal._claim(op.pk))
        op.refresh_from_db()
        self.assertEqual(op.state, "blocked")
        self.assertFalse(removal.recheck(op.pk))

    def test_withdraw_only_closes_the_exact_pr_and_preserves_draft(self):
        self.article.pr_url = PR
        self.article.publish_status = "pr_open"
        self.article.save()
        self.site.repository_mutations.create(generation=self.site.generation, operation_id="owned",
            pr_url=PR, branch="mlai/article", status="applied", head_sha=HEAD, base_sha=BASE, run_id=self.article.source_run_id,
            files=[{"kind": "published_article", "path": self.article.content_path}])
        pull = {"head": {"sha": HEAD, "ref": "mlai/article"}, "state": "open", "merged": False, "changed_files": 1}
        self.enterContext(patch.object(provider, "_provider_rows", return_value=[
            {"filename": self.article.content_path, "status": "added"}]))
        with patch.object(provider, "credential"), patch.object(provider, "_pull", side_effect=[
                pull, pull, dict(pull, state="closed")]), patch.object(provider.http_client, "patch") as close:
            op = self.reviewed("withdraw")
            self.assertFalse(removal.public_record(op, user=self.owner)["removePage"])
            op = self.advance(self.accept())
            self.assertEqual(op.state, "completed", op.receipt)
            close.assert_called_once()
            self.assertEqual(close.call_args.kwargs["json"], {"state": "closed"})
        self.article.refresh_from_db()
        self.assertEqual(self.article.publish_status, "pr_closed")
        self.assertFalse(archive_records(self.org))
        self.worker.assert_not_called()

    def test_bound_read_and_write_credentials_recheck_exact_final_scope(self):
        from integrations.services import github_app
        from .website_tokens import mint_website_token
        op = self.request()
        wire = {**contract_for(self.site), **provider.worker_scope(op.payload),
                "domain": self.org.domain, "operation_id": str(op.pk), "run_id": str(op.pk),
                "operation_attempt": "1", "deletion_epoch": "0"}
        token = github_app.GitHubInstallationToken("synthetic", None, "900", self.site.github_repo)
        with patch.object(github_app, "create_installation_access_token", return_value=token), \
                patch("content_factory.website_connections.require_unlocked_remote_call"):
            read = mint_website_token(wire, action="restoration_read")
            self.assertEqual(read["permission_mode"], "read")
            self.advance(op)
            self.acceptance = {**self.body, "confirmed": True, "operation_id": str(op.pk),
                               "proposal_digest": op.payload["review_digest"]}
            op = self.accept()
            op.payload["submitted"] = True
            op.save()
            approved = {**wire, "expected_base_sha": BASE, "expected_source_sha": BASE,
                        "plan_digest": "1" * 64, "approved": "true"}
            grant = mint_website_token(approved, permission_mode="write", action="restoration")
            self.assertEqual(grant["permission_mode"], "write")
            for patch_data in ({"plan_digest": "2" * 64}, {"website_connection_id": str(uuid4())},
                               {"connection_generation": 99}, {"branch": "elsewhere"}):
                with self.assertRaises(WebsiteAuthorityError):
                    mint_website_token({**approved, **patch_data}, permission_mode="write", action="restoration")
            op.payload["reconciling"] = True
            op.save()
            with self.assertRaises(WebsiteAuthorityError):
                mint_website_token(approved, permission_mode="write", action="restoration")

    def test_no_pr_when_original_pages_or_deployment_unverified(self):
        op = self.request()
        with patch.object(provider, "credential"), patch.object(provider, "_deployed", return_value=False) as ci, \
                patch.object(provider, "read_ci_provider_json", return_value={"sha": BASE}), \
                patch.object(provider, "_observe", return_value=False) as live:
            self.preflight.side_effect = original_preflight
            self.advance(op)
            live.assert_not_called()
            self.assertEqual(op.state, "blocked")
            ci.return_value = True
            self.assertEqual(self.advance(self.request()).state, "blocked")
            live.assert_called_once()
        self.worker.assert_not_called()

    def test_actual_chat_entrypoints_beat_the_generic_action_route(self):
        from django.urls import resolve
        from rest_framework.test import APIClient
        from community_chat.my_startup_views import WebsiteArticleRemovalView
        client = APIClient()
        client.force_authenticate(user=self.owner)
        for suffix in ("", "/"):
            url = "/api/v1/my-startup/vibe-marketing/website-connection/removal" + suffix
            self.assertEqual(resolve(url).func.view_class, WebsiteArticleRemovalView)
            response = client.post(url, {**self.data, "phase": "plan"}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(response.data["removal"]["canCancel"])
            result = client.get(url, {"company_id": self.company_id})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.data, response.data)
            self.assertIn("no-store", result["Cache-Control"])

    def test_verified_move_preserves_old_placements_outside_current_inventory(self):
        previous = dict(id=str(self.article.pk), published=True, sourceVerified=True,
            siteUrl="https://old.example.test", githubRepo="old/site", appRoot=".", branch="main",
            sourceRunId=self.article.source_run_id)
        receipt = self.site.operations.create(generation=self.site.generation, action="disconnect", state="completed",
            payload={"retained_placements": [previous]}, idempotency_key="old-site")
        fresh = self.post("new")
        summary = capabilities(self.config)
        self.assertEqual((summary["previousPublishedCount"], summary["publishedCount"]), (1, 1))
        self.assertEqual(summary["previousSite"]["siteUrl"], previous["siteUrl"])
        self.assertEqual(self.request().state, "blocked")
        op = self.request("all")
        self.assertEqual([r["id"] for r in op.payload["inventory"]["selected"]], [str(fresh.pk)])
        receipt.payload["retained_placements"][0]["sourceVerified"] = False
        receipt.save()
        self.assertIsNone(capabilities(self.config)["previousSite"])
        removal.change_request(self.config, self.owner, self.company_id, {"phase": "cancel", "operation_id": str(op.pk)})
        self.assertEqual(self.request("all").state, "blocked")

    def test_failed_pre_submission_check_can_be_dismissed_after_confirmation(self):
        self.reviewed()
        op = self.accept()
        self.verify.side_effect = removal.invalid()
        self.advance(op)
        self.assertEqual(op.state, "blocked")
        self.assertTrue(removal.public_record(op, user=self.owner)["canCancel"])
        removal.change_request(self.config, self.owner, self.company_id, {"phase": "cancel", "operation_id": str(op.pk)})
        op.refresh_from_db()
        self.assertEqual(op.state, "cancelled")
        self.worker.assert_called_once()

    def test_deployment_status_requires_success_exact_head_current_production_and_origin(self):
        deployment = {"id": 5, "sha": MERGED, "ref": "main", "production_environment": True,
                      "transient_environment": False, "environment": "production"}
        status = {"id": 12, "state": "success", "environment_url": "https://" + self.org.domain}
        for rows, states, expected in (
            ([deployment], [status], True),
            ([deployment, dict(deployment, id=6, sha=BASE)], [status], False),
            ([dict(deployment, ref="staging")], [status], False),
            ([dict(deployment, production_environment=False)], [status], False),
            ([deployment], [dict(status, state="failure")], False),
            ([deployment], [dict(status, environment_url="https://other.test")], False),
            ([deployment], [], False),
        ):
            with patch.object(provider, "_provider_rows", side_effect=[rows, states]):
                self.assertEqual(provider._deployed(self.site, MERGED, {}), expected)

    def test_public_checks_reject_generic_200_broken_navigation_and_missing_retained_title(self):
        self.post("retained")
        op = self.request()
        inv = op.payload["inventory"]
        directory = (b"<title>News</title><main><h1>All articles</h1><a href='/blog/first'>First</a>"
                     b"<a href='/blog/retained'>Retained story</a></main>")
        article = b"<title>Retained</title><main><h1>Retained</h1><p>The actual body of our article.</p></main>"
        generic = b"<title>Login</title><main><h1>Please sign in</h1><p>We need your account to continue.</p></main>"
        def observe(path, page, **kwargs):
            with patch("content_factory.website_live_fetch.fetch_live_route", return_value=(page, {})):
                return provider._observe(self.org.domain, path, 200, kwargs.pop("removed", set()), inventory=inv, **kwargs)
        reference = observe("/blog", directory)
        self.assertTrue(reference)
        original = {"signatures": {"/blog": reference}}
        self.assertFalse(observe("/blog", directory, removed={"/blog/first"}, original=original))
        self.assertFalse(observe("/blog", article, original=original))
        self.assertFalse(observe("/", generic))
        self.assertTrue(observe("/blog/retained", article))
        self.assertFalse(observe("/blog/retained", article.replace(b"Retained", b"Wrong post")))

    def test_deployment_credential_is_single_repository_read_only(self):
        from integrations.services import github_app
        permissions = dict(deployments="read", pull_requests="read", contents="read")
        keys = dict(installation_id="900", repository="banksia/website", permission_mode="read",
                    repository_id=777, permission_profile="deployment_evidence", use_cache=False)
        with self.assertRaises(github_app.GitHubAppTokenError):
            github_app.create_installation_access_token(**{**keys, "permission_mode": "write"})
        with patch.object(github_app, "_github_app_jwt", return_value="synthetic"), \
                patch.object(github_app.http_requests, "get") as grants, \
                patch.object(github_app.http_requests, "post") as mint, \
                patch.object(github_app.http_requests, "delete") as revoke:
            grants.return_value.status_code = 200
            grants.return_value.json.return_value = {"permissions": permissions}
            mint.return_value.status_code = 201
            mint.return_value.json.return_value = {"permissions": permissions, "token": "synthetic"}
            github_app.create_installation_access_token(**keys)
            self.assertEqual(mint.call_args.kwargs["json"], {"permissions": permissions, "repository_ids": [777]})
            mint.return_value.json.return_value = {"permissions": dict(permissions, deployments="write"), "token": "synthetic"}
            with self.assertRaises(github_app.GitHubAppTokenError):
                github_app.create_installation_access_token(**keys)
            revoke.assert_called_once()

    def test_lost_submission_then_closed_pr_needs_verified_provider_readback(self):
        self.reviewed()
        op = self.accept()
        self.worker.side_effect = TimeoutError()
        self.advance(op)
        result = dict(worker_response(op, apply=True), status="attention_required")
        with self.assertRaises(WebsiteAuthorityError):
            provider.validate_applied(op, dict(result, head_sha=""))
        self.worker.side_effect = [result]
        self.advance(op)
        self.assertEqual(op.state, "awaiting_merge")
        self.assertTrue(self.worker.call_args.kwargs["reconcile_only"])
        pull = {"head": {"sha": HEAD, "ref": result["branch"]}, "state": "closed", "merged": False}
        with patch.object(provider, "credential"), patch.object(provider, "_pull", return_value=pull) as read:
            self.advance(op)
            read.assert_called_once()
        self.assertEqual(op.state, "cancelled")
        self.assertFalse(archive_records(self.org))

    def test_legacy_workflow_inverse_is_blocked_before_new_journey_approval(self):
        op = self.request("all")
        result = worker_response(op)
        result["changes"].append({"path": ".github/workflows/mlai-articles-verification.yml", "operation": "delete"})
        self.worker.side_effect = [result]
        with patch("content_factory.website_live_verification.new_journey_selected", return_value=True), \
                patch("integrations.services.github_app.require_installation_workflow_permissions") as permission:
            self.advance(op)
            permission.assert_not_called()
        self.assertEqual(op.state, "blocked")
        self.assertFalse(removal.public_record(op, user=self.owner)["canApply"])
        self.assertNotIn("submitted", op.payload)

    def test_split_publish_and_pr_receipts_prove_exact_change_only(self):
        self.article.pr_url, self.article.publish_status = PR, "pr_open"
        self.article.save()
        identity = dict(generation=self.site.generation, status="applied", run_id=self.article.source_run_id,
                        branch="mlai/article")
        push = self.site.repository_mutations.create(**identity, operation_id="push", base_sha=BASE, head_sha=HEAD,
            files=[{"kind": "published_article", "path": self.article.content_path}])
        receipt = self.site.repository_mutations.create(**identity, operation_id="pr", base_sha=HEAD, pr_url=PR)
        pull = {"head": {"sha": HEAD, "ref": "mlai/article"}, "state": "open", "merged": False, "changed_files": 1}
        with patch.object(provider, "credential"), patch.object(provider, "_pull", return_value=pull), \
                patch.object(provider, "_provider_rows", return_value=[{"filename": self.article.content_path, "status": "added"}]):
            op = self.reviewed("withdraw")
            self.assertEqual(op.payload["plan"]["head_sha"], HEAD)
            pull["changed_files"] = 2
            self.assertEqual(self.advance(self.request("withdraw")).state, "blocked")
            pull["changed_files"] = 1
            receipt.base_sha = BASE
            receipt.save()
            self.assertEqual(self.advance(self.request("withdraw")).state, "blocked")
            receipt.base_sha = HEAD
            receipt.save()
            push.run_id = "other"
            push.save()
            self.assertEqual(self.advance(self.request("withdraw")).state, "blocked")

    def test_teammate_does_not_see_or_receive_unavailable_owner_actions(self):
        from .website_lifecycle import project_owner
        other = SimpleNamespace(pk=self.owner.pk + 1, is_active=True)
        for actor, allowed in ((self.owner, True), (other, False)):
            context = SimpleNamespace(organization=self.org, company=self.built.company,
                                      profile=SimpleNamespace(user=actor))
            journey = {}
            project_owner(journey, context, self.config)
            self.assertEqual(journey["removalEnabled"], allowed)
            self.assertEqual(journey["bulkRemovalEnabled"], allowed)
            self.assertEqual(journey["publishedCount"], 1)
        with self.assertRaises(WebsiteAuthorityError):
            removal.plan(self.config, other, self.company_id, self.data)
        self.worker.assert_not_called()

    def test_multiple_single_removals_use_only_remaining_active_placements(self):
        next_article = self.post("second")
        with patch.object(provider, "observe", return_value=("completed", {"sha": MERGED}, 0)):
            first = self.advance(self.proposed())
            self.assertEqual(first.state, "completed")
            self.data["article_id"] = str(next_article.pk)
            second = self.proposed()
            self.assertEqual(second.payload["inventory"]["retained"], [])
            self.assertEqual(second.payload["inventory"]["selected"][0]["id"], str(next_article.pk))
            self.advance(second)
            self.assertEqual(second.state, "completed")
        self.assertEqual(len(archive_records(self.org)), 2)
        self.assertEqual(capabilities(self.config)["publishedCount"], 0)
