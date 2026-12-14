"""Broker checks using only the database-free harness and local doubles."""
from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch
from uuid import uuid4

from django.template.loader import render_to_string
from django.test import SimpleTestCase, override_settings
from django.urls import Resolver404, resolve
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_runtime import admission, authentication, hermes_policy as policy, hermes_views as hv
from agent_runtime import model_proxy, runtime, sources, views
from agent_runtime.models import AgentAuditEvent, AgentResponsibility, AgentTask
from agent_runtime.policy import AgentPermissionDenied, authorize


CHANNEL = "slack:T1:C1"
URLCONF = "agent_runtime.hermes_urls"
ADMIT = "a" * 40
WORKER = "w" * 40


def review():
    owner = NS(pk=1, is_authenticated=True, is_active=True)
    app = NS(pk=uuid4(), owner=owner, owner_id=1, runtime="hermes", app_id=policy.APP_ID,
             is_active=True, name="Roo", state="active", community_id=None, organization_id=None,
             save=MagicMock())
    grant = NS(pk=uuid4(), generation=2, revoked_at=None, expires_at=timezone.now() + timedelta(days=7),
               installation=app, installation_id=app.pk, resources=[CHANNEL], scopes=sorted(policy.REVIEW))
    return NS(pk=uuid4(), status="running", generation=2, resource=CHANNEL,
              lease_token=uuid4(), lease_epoch=5, lease_expires_at=timezone.now()+timedelta(minutes=1),
              deadline_at=timezone.now()+timedelta(minutes=4), responsibility_id=None,
              delivery={}, grant_id=grant.pk, grant=grant)


@override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_HERMES_TASKS_ENABLED=True,
                   AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED=False, AGENT_RUNTIME_MODEL_NAME="review-model",
                   AGENT_RUNTIME_MODEL_BASE_URL="https://provider.invalid/v1", AGENT_RUNTIME_MODEL_API_KEY="fake",
                   AGENT_RUNTIME_MODEL_INPUT_MICROUNITS_PER_MILLION=100, AGENT_RUNTIME_SLACK_READ_ENABLED=True,
                   AGENT_RUNTIME_MODEL_OUTPUT_MICROUNITS_PER_MILLION=500,
                   AGENT_RUNTIME_WORKER_KEY=WORKER, AGENT_RUNTIME_ADMISSION_KEY=ADMIT)
class PrivateReviews(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.task = review()
        self.grant = self.task.grant
        self.owner = self.grant.installation.owner
        self.command = dict(team_id="T1", channel_id="C1", user_id="U1",
                            source_event_id="slack:T1:Ev1", instruction="Review this thread")
        self.enterContext(patch.object(views.RuntimeView, "throttle_classes", ()))

    def post(self, route, data, key=None, owner=False):
        path = "/" + route
        view, args, kwargs = resolve(path, urlconf=URLCONF)
        request = self.factory.post(path, data, format="json", HTTP_AUTHORIZATION="Bearer " + key if key else "")
        if owner:
            force_authenticate(request, user=self.owner)
        return view(request, *args, **kwargs)

    def test_mount_does_not_publish_general_runtime(self):
        for path in ("oauth/token/", "actions/", "internal/events/", "tools/", "tasks/", "subscriptions/"):
            with self.subTest(path=path), self.assertRaises(Resolver404):
                resolve("/"+path, urlconf=URLCONF)

    @override_settings(AGENT_RUNTIME_ENABLED=False)
    def test_disabled_early(self):
        self.assertEqual(self.post("internal/tasks/claim/", {"worker_id": "w"}, WORKER).status_code, 404)

    def test_distinct_service_secrets_and_exact_command(self):
        with patch.object(admission, "admit_slack_command") as admit:
            for secret in ("", WORKER, "no"):
                self.assertIn(self.post("internal/tasks/admit-slack/", self.command, secret).status_code, (401, 403))
            with override_settings(AGENT_RUNTIME_WORKER_KEY=ADMIT):
                self.assertEqual(self.post("internal/tasks/admit-slack/", self.command, ADMIT).status_code, 403)
            self.assertEqual(self.post("internal/tasks/admit-slack/", {**self.command, "grant": "mine"}, ADMIT).status_code, 400)
            admit.assert_not_called()
            admit.return_value = NS(pk=uuid4(), status="queued"), True
            receipt = self.post("internal/tasks/admit-slack/", self.command, ADMIT)
            self.assertEqual(receipt.status_code, 202)
            self.assertTrue(receipt.data["new"])
            self.assertEqual(receipt["Cache-Control"], "no-store")
            admit.assert_called_once_with(**self.command, hermes_only=True)

    def test_production_route_switch(self):
        from importlib.util import module_from_spec, spec_from_file_location
        from pathlib import Path
        path = Path(__file__).resolve().parents[2] / "mlai" / "urls.py"
        for enabled in (False, True):
            with override_settings(AGENT_RUNTIME_HERMES_TASKS_ENABLED=enabled):
                spec = spec_from_file_location("mlai._test_private_mount", path)
                urls = module_from_spec(spec)
                spec.loader.exec_module(urls)
                root = "/api/v1/agent-runtime/"
                if enabled:
                    self.assertIs(resolve(root+"internal/tasks/claim/", urlconf=urls).func.view_class, hv.Claim)
                    self.assertIs(resolve(root+"connected/", urlconf=urls).func.view_class, hv.Connected)
                else:
                    with self.assertRaises(Resolver404):
                        resolve(root+"internal/tasks/claim/", urlconf=urls)

    @override_settings(AGENT_RUNTIME_MODEL_INPUT_MICROUNITS_PER_MILLION=0)
    def test_misconfigured_model_rejects_work_but_preserves_stop_controls(self):
        with patch.object(admission, "admit_slack_command") as admit, patch.object(runtime, "claim_task") as claim:
            self.assertEqual(self.post("internal/tasks/admit-slack/", self.command, ADMIT).status_code, 403)
            self.assertEqual(self.post("internal/tasks/claim/", {"worker_id":"w"}, WORKER).status_code, 403)
            admit.assert_not_called()
            claim.assert_not_called()
        with patch.object(hv, "grants"), patch.object(hv, "get_object_or_404"), \
                patch.object(views, "get_object_or_404"), patch.object(runtime, "cancel_task", return_value=self.task) as cancel:
            self.assertEqual(self.post(f"tasks/{self.task.pk}/cancel/", {}, owner=True).status_code, 200)
            cancel.assert_called_once_with(self.task.pk, owner=self.owner)

    def test_schedule_exact_permission_and_cadence_only(self):
        route = f"grants/{self.grant.pk}/responsibilities/"
        body = {"name":"Review", "resource":CHANNEL, "instruction":"Review current decisions",
                "next_run_at": (timezone.now()+timedelta(hours=1)).isoformat(), "interval_seconds":86400}
        self.enterContext(patch.object(hv, "grants"))
        self.enterContext(patch.object(hv, "get_object_or_404", return_value=self.grant))
        self.assertEqual(self.post(route, body, owner=True).status_code, 403)
        self.grant.scopes = sorted(policy.RECURRING)
        self.assertEqual(self.post(route, body, owner=True).status_code, 403)
        with override_settings(AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED=True):
            for change in ({"interval_seconds":300}, {"limits":{"max_model_calls":99}}, {"delivery":{"mode":"notify"}},
                           {"next_run_at": (timezone.now()-timedelta(minutes=1)).isoformat()}):
                self.assertEqual(self.post(route, {**body, **change}, owner=True).status_code, 400)
            self.assertEqual(self.post(route, {**body,"resource":"slack:T1:C2"}, owner=True).status_code, 403)
            self.enterContext(patch.object(runtime, "_grant", return_value=self.grant))
            self.enterContext(patch.object(hv.transaction, "atomic", return_value=nullcontext()))
            self.enterContext(patch.object(views, "get_object_or_404"))
            self.enterContext(patch.object(runtime, "audit"))
            self.enterContext(patch.object(policy, "require_binding"))
            self.enterContext(patch.object(sources, "live_access", return_value=True))
            controls = self.enterContext(patch.object(AgentResponsibility, "objects"))
            controls.filter.return_value.exists.return_value = False
            controls.create.return_value = NS(pk=uuid4(), next_run_at=timezone.now())
            self.grant.max_task_seconds = 300
            self.assertEqual(self.post(route, body, owner=True).status_code, 201)
            controls.create.assert_called_once()
            self.assertNotIn("delivery", controls.create.call_args.kwargs)
            controls.filter.return_value.exists.return_value = True
            self.assertEqual(self.post(route, body, owner=True).status_code, 400)

    def test_source_identity_format_rejected_before_queries(self):
        for suffix in ("other", "mlai-chat:1", "Ev1:spoof", "Ev"):
            with self.subTest(suffix=suffix), self.assertRaises(ValidationError):
                admission.admit_slack_command(**{**self.command, "source_event_id": "slack:T1:" + suffix}, hermes_only=True)

    def test_prior_event_must_still_be_owned_current_and_bound(self):
        from integrations.models import ExternalServiceConnection
        self.enterContext(patch("agent_runtime.hermes_member.owner_ids", return_value=[]))
        duplicate = self.task
        duplicate.instruction = self.command["instruction"]
        connections = self.enterContext(patch.object(ExternalServiceConnection, "objects"))
        connections.filter.return_value.values_list.return_value.distinct.return_value.__getitem__.return_value = [1]
        self.enterContext(patch.object(admission.transaction, "atomic", return_value=nullcontext()))
        users = self.enterContext(patch.object(admission, "get_user_model"))
        users.return_value.objects.select_for_update.return_value.get.return_value = self.owner
        tasks = self.enterContext(patch.object(AgentTask, "objects"))
        tasks.filter.return_value.select_related.return_value.order_by.return_value.__getitem__.return_value = [duplicate]
        access = self.enterContext(patch.object(admission, "slack_authority", return_value=nullcontext()))
        bind = self.enterContext(patch.object(admission, "require_binding"))
        with patch.object(self.grant, "generation", 3), self.assertRaises(AgentPermissionDenied):
            admission.admit_slack_command(**self.command, hermes_only=True)
        with patch.object(self.grant.installation, "app_id", ""), self.assertRaises(AgentPermissionDenied):
            admission.admit_slack_command(**self.command, hermes_only=True)
        with patch.object(self.grant.installation, "owner_id", 2), self.assertRaises(PermissionDenied):
            admission.admit_slack_command(**self.command, hermes_only=True)
        self.assertEqual(admission.admit_slack_command(**self.command, hermes_only=True), (duplicate, False))
        bind.assert_called_once_with(self.grant, CHANNEL)
        access.assert_called_once_with(self.owner, CHANNEL, expected_slack_user="U1", hermes=True)

    def test_no_inherited_installation_or_capabilities(self):
        policy.require_task(self.task, self.grant)
        for obj, field, dangerous in (
            (self.grant, "resources", [CHANNEL, "slack:T1:C2"]), (self.grant, "scopes", [*policy.REVIEW, "web:access"]),
            (self.task, "delivery", {"mode":"notify"}), (self.task, "grant_id", uuid4()),
            (self.task, "responsibility_id", uuid4()), (self.grant.installation, "community_id", uuid4()),
            (self.grant.installation, "organization_id", uuid4()), (self.grant.installation, "app_id", ""),
            (self.grant.installation, "state", "suspended"), (self.task, "resource", "slack:T1:C2"),
        ):
            with self.subTest(field=field), patch.object(obj, field, dangerous), self.assertRaises(AgentPermissionDenied):
                policy.require_task(self.task, self.grant)

    def test_disconnected_account_new_link_or_missing_binding_deny(self):
        from integrations.models import ExternalServiceConnection
        connections = self.enterContext(patch.object(ExternalServiceConnection, "objects"))
        identities = connections.filter.return_value.values_list.return_value.distinct.return_value.__getitem__
        identities.return_value = ["U1"]
        generation = self.enterContext(patch("integrations.services.slack_oauth_authority.current_slack_oauth_generation", return_value=1))
        audit = self.enterContext(patch.object(AgentAuditEvent, "objects"))
        records = audit.filter.return_value.values_list.return_value.__getitem__
        binding = policy.account_binding(self.grant, CHANNEL)
        records.return_value = [{"binding": binding}]
        live = MagicMock(return_value=True)
        authorize(self.grant, "messages:read", CHANNEL, access_checker=live)
        for ids, current, rows in ((["U2"], 1, records.return_value), (["U1"], 2, records.return_value),
                                   (["U1"], 1, []), (["U1", "U2"], 1, records.return_value)):
            identities.return_value, generation.return_value, records.return_value = ids, current, rows
            with self.assertRaises(AgentPermissionDenied):
                authorize(self.grant, "messages:read", CHANNEL, access_checker=live)
        live.assert_called_once()

    def test_chat_grant_binding_never_follows_replacement_or_revocation(self):
        from integrations.models import ExternalServiceConnection
        conn = self.enterContext(patch.object(ExternalServiceConnection, "objects"))
        conn.filter.return_value.values_list.return_value.distinct.return_value.__getitem__.return_value = []
        linked = self.enterContext(patch("agent_runtime.hermes_member.chat_connection"))
        linked.return_value = (object(), ["g1", "org1", "U1", 1])
        events = self.enterContext(patch.object(AgentAuditEvent, "objects"))
        events.filter.return_value.values_list.return_value.__getitem__.return_value = [
            {"binding": policy.account_binding(self.grant, CHANNEL)}]
        policy.require_binding(self.grant, CHANNEL)
        for new in (["g2", "org1", "U1", 1], ["g1", "org2", "U1", 1], ["g1", "org1", "U1", 2]):
            linked.return_value = (object(), new)
            with self.assertRaises(AgentPermissionDenied):
                policy.require_binding(self.grant, CHANNEL)
        linked.side_effect = PermissionDenied("revoked")
        with self.assertRaises(AgentPermissionDenied):
            policy.require_binding(self.grant, CHANNEL)

    def test_admission_cannot_choose_between_personal_and_chat_owners(self):
        from integrations.models import ExternalServiceConnection
        conn = self.enterContext(patch.object(ExternalServiceConnection, "objects"))
        conn.filter.return_value.values_list.return_value.distinct.return_value.__getitem__.return_value = [1]
        with patch("agent_runtime.hermes_member.owner_ids", return_value=[2]), self.assertRaises(PermissionDenied):
            admission.admit_slack_command(**self.command, hermes_only=True)

    @override_settings(AGENT_RUNTIME_SLACK_WORKSPACES=["T1"], AGENT_RUNTIME_SLACK_CHANNEL_IDS=["C1"])
    def test_personal_chat_source_requires_private_review_and_live_public_membership(self):
        from integrations.models import ExternalServiceConnection
        conn = self.enterContext(patch.object(ExternalServiceConnection, "objects"))
        conn.select_for_update.return_value.filter.return_value.order_by.return_value.first.return_value = None
        users = self.enterContext(patch.object(sources, "get_user_model"))
        users.return_value.objects.select_for_update.return_value.get.return_value = self.owner
        self.enterContext(patch.object(sources.transaction, "atomic", return_value=nullcontext()))
        self.enterContext(patch("integrations.services.slack_oauth_authority.current_slack_oauth_generation", return_value=3))
        self.enterContext(patch("integrations.services.slack_oauth_authority.connection_slack_oauth_generation", return_value=3))
        linked = self.enterContext(patch("agent_runtime.hermes_member.chat_connection"))
        linked.return_value = (NS(provider_metadata={"authed_user":{"id":"U1"},"team":{"id":"T1"}},
            access_token="synthetic", scopes=["channels:read","channels:history"], token_expires_at=None), [])
        self.enterContext(patch.object(sources, "WebClient"))
        requests = self.enterContext(patch.object(sources, "_call"))
        self.assertFalse(sources.live_access(self.owner, "messages:read", CHANNEL))
        with self.assertRaises(PermissionDenied), sources.slack_authority(self.owner, CHANNEL, write=True, hermes=True):
            self.fail("Roo cannot post")
        linked.assert_not_called()
        identity = {"team_id":"T1", "user_id":"U1"}
        public = {"id":"C1", "is_member":True, "is_channel":True}
        for change in ({"is_member":False}, {"is_private":True}, {"is_ext_shared":True}, {"is_archived":True}):
            requests.side_effect = [identity, {"channel":{**public, **change}}]
            self.assertFalse(sources.live_access(self.owner, "messages:read", CHANNEL, hermes=True))
        requests.side_effect = [identity, {"channel":public}, {"messages":[{"text":"test"}]}]
        page = sources.read_messages(self.owner, CHANNEL, thread_id="12.34", hermes=True)
        self.assertEqual(page["messages"][0]["text"], "test")
        self.assertEqual(requests.call_args.args[2], "conversations_replies")

    def test_consent_never_takes_caller_supplied_permissions(self):
        for data in ({"resource": CHANNEL, "scopes":["messages:write"]}, {"resource": "slack:T1:D1"},
                     {"resource": CHANNEL, "owner":2}, {"resource": CHANNEL, "allow_schedules": True}):
            self.assertIn(self.post("connected/", data, owner=True).status_code, (400,403))

    def test_consent_creates_scoped_week_with_link_binding(self):
        self.enterContext(patch.object(hv.transaction, "atomic", return_value=nullcontext()))
        users = self.enterContext(patch.object(hv, "get_user_model"))
        users.return_value.objects.select_for_update.return_value.get.return_value = self.owner
        grants = self.enterContext(patch.object(hv, "grants"))
        grants.return_value.filter.return_value.exists.return_value = False
        make = self.enterContext(patch.object(hv.oauth, "create_grant", return_value=self.grant))
        audit = self.enterContext(patch.object(runtime, "audit"))
        self.enterContext(patch.object(policy, "account_binding", return_value="digest"))
        response = self.post("connected/", {"resource": CHANNEL}, owner=True)
        self.assertEqual(response.status_code, 201)
        make.assert_called_once_with(self.owner, name="Roo private review", runtime="hermes",
                                     scopes=sorted(policy.REVIEW), resources=[CHANNEL], expires_in_days=7, hermes_review=True)
        audit.assert_called_once_with("hermes.account_bound", grant=self.grant, binding="digest")
        grants.return_value.filter.return_value.exists.return_value = True
        self.assertEqual(self.post("connected/", {"resource": CHANNEL}, owner=True).status_code, 400)
        make.assert_called_once()

    def test_list_results_requires_owner_and_online_source_authority(self):
        self.enterContext(patch.object(hv.transaction, "atomic", return_value=nullcontext()))
        self.enterContext(patch.object(runtime, "_grant", return_value=self.grant))
        grants = self.enterContext(patch.object(hv, "grants"))
        self.enterContext(patch.object(hv, "get_object_or_404", return_value=self.grant))
        self.enterContext(patch.object(policy, "require_binding"))
        rows = self.enterContext(patch.object(AgentTask, "objects"))
        item = NS(pk=uuid4(), instruction="Test", status="completed", result={"text":"secret", "_hidden":1},
                  created_at=timezone.now(), error_code="")
        rows.filter.return_value.order_by.return_value.__getitem__.return_value = [item]
        for allowed in (False,True):
            request = self.factory.get("/")
            force_authenticate(request, user=self.owner)
            with patch.object(sources, "live_access", return_value=allowed) as live:
                response = hv.Tasks.as_view()(request, grant_id=self.grant.pk)
                live.assert_called_once_with(self.owner, "messages:read", CHANNEL, hermes=True)
            self.assertEqual(response.status_code, 200 if allowed else 403)
            self.assertEqual("secret" in str(response.data), allowed)
            self.assertNotIn("_hidden", str(response.data))
            grants.assert_called_with(self.owner)
            rows.filter.assert_called_with(grant=self.grant, generation=2, resource=CHANNEL, delivery={})

    @override_settings(AGENT_RUNTIME_SLACK_WORKSPACES=["T1"], AGENT_RUNTIME_SLACK_CHANNEL_IDS=["C1"])
    def test_preflight_requires_live_controller_and_exact_channel_without_claiming(self):
        def check(key=ADMIT, channel="C1"):
            request = self.factory.get("/", {"team":"T1", "channel":channel}, HTTP_AUTHORIZATION="Bearer " + key)
            return hv.Admit.as_view()(request)

        with patch.object(hv, "cache") as cache, patch.object(runtime, "claim_task", return_value=None) as claim:
            cache.get.return_value = None
            self.assertEqual(check().status_code, 503)
            self.assertIn(check(WORKER).status_code, (401, 403))
            claim.assert_not_called()
            self.post("internal/tasks/claim/", {"worker_id":"w"}, ADMIT)
            cache.set.assert_not_called()
            self.post("internal/tasks/claim/", {"worker_id":"w"}, WORKER)
            cache.set.assert_called_once_with(hv._worker_marker(), True, timeout=60)
            cache.get.return_value = True
            self.assertEqual(check().data, {"ready":True, "mode":"private-review"})
            self.assertEqual(check(channel="C2").status_code, 503)
            with override_settings(AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED=True):
                self.assertEqual(check().status_code, 503)
            claim.assert_called_once()

    def test_claim_authority_and_default_no_scheduler(self):
        with patch.object(runtime, "claim_task", return_value=None) as claim, \
             patch.object(runtime, "schedule_due_responsibilities") as schedule:
            for key in ("", ADMIT):
                self.assertIn(self.post("internal/tasks/claim/", {"worker_id":"w"}, key).status_code, (401,403))
            claim.assert_not_called()
            self.assertEqual(self.post("internal/tasks/claim/", {"worker_id":"w"}, WORKER).data, {"task":None})
            claim.assert_called_once_with(access_checker=sources.live_access, worker_id="w", hermes_only=True)
            schedule.assert_not_called()
            with override_settings(AGENT_RUNTIME_HERMES_SCHEDULES_ENABLED=True):
                self.post("internal/tasks/claim/", {"worker_id":"w"}, WORKER)
                schedule.assert_called_once_with(access_checker=sources.live_access, hermes_only=True, limit=1)

    def test_claim_cannot_reuse_a_successor_lease(self):
        newer = NS(**{**vars(self.task), "lease_epoch":6, "lease_token":uuid4()})
        with patch.object(runtime, "claim_task", return_value=self.task), \
                patch.object(hv.transaction, "atomic", return_value=nullcontext()), \
                patch.object(runtime, "_task_with_grant_lock", return_value=newer), \
                patch.object(hv.oauth, "issue_credential") as issue:
            self.assertEqual(self.post("internal/tasks/claim/", {"worker_id":"w"}, WORKER).status_code, 400)
            issue.assert_not_called()

    def test_separate_audiences_on_successful_claim(self):
        with patch.object(runtime, "claim_task", return_value=self.task), \
                patch.object(hv.transaction, "atomic", return_value=nullcontext()), \
                patch.object(runtime, "_task_with_grant_lock", return_value=self.task), \
                patch.object(runtime, "_authorize_task"), patch.object(views, "task_payload", return_value={}), \
                patch.object(hv.oauth, "issue_credential", side_effect=[("tool", None), ("model", None)]) as issue:
            response = self.post("internal/tasks/claim/", {"worker_id":"w"}, WORKER)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.data["task"]["capabilities"]["public_web"])
            self.assertEqual([c.kwargs["audience"] for c in issue.call_args_list],
                             [policy.TOOL_AUDIENCE, policy.MODEL_AUDIENCE])

    def test_queue_filters_do_not_overlap(self):
        qs = MagicMock()
        policy.partition(qs, hermes_only=False)
        qs.exclude.assert_called_once_with(grant__installation__app_id=policy.APP_ID)
        policy.partition(qs, hermes_only=True)
        qs.filter.assert_called_once_with(grant__installation__app_id=policy.APP_ID,
                                         grant__installation__organization_id__isnull=True,
                                         grant__installation__community_id__isnull=True,
                                         grant__installation__runtime="hermes",
                                         resource__startswith="slack:", delivery={})

    def test_controls_not_other_grants_and_no_artifacts(self):
        with patch.object(hv, "get_object_or_404") as get, patch.object(hv, "grants") as owners:
            get.side_effect = hv.NotFound()
            for path in (f"tasks/{uuid4()}/cancel/", f"grants/{uuid4()}/revoke/", f"responsibilities/{uuid4()}/stop/"):
                self.assertEqual(self.post(path, {}, owner=True).status_code, 404)
                owners.assert_called_with(self.owner)
        with patch.object(hv, "get_object_or_404"), patch.object(views.CompleteTaskView, "post") as complete:
            response = self.post(f"internal/tasks/{self.task.pk}/complete/", {"artifacts":[{"name":"x"}]}, WORKER)
            self.assertEqual(response.status_code, 400)
            complete.assert_not_called()

    def test_stopping_schedule_also_fences_current_work_without_source_reads(self):
        self.enterContext(patch.object(hv, "grants"))
        row = NS(pk=uuid4(), grant_id=self.grant.pk)
        with patch.object(hv, "get_object_or_404", return_value=row), patch.object(runtime, "_grant", return_value=self.grant), \
                patch.object(hv.transaction, "atomic", return_value=nullcontext()), patch.object(AgentTask, "objects"), \
                patch.object(AgentResponsibility, "objects") as schedules, patch.object(runtime, "locked", return_value=[self.task]), \
                patch.object(runtime, "_cancel_locked") as cancel, patch.object(runtime, "audit"):
            response = self.post(f"responsibilities/{row.pk}/stop/", {}, owner=True)
            self.assertEqual(response.status_code, 200)
            cancel.assert_called_once()
            schedules.filter.return_value.update.assert_called_once_with(is_active=False)

    def test_mcp_only_task_token_and_four_read_tools(self):
        principal = authentication.AgentPrincipal(self.grant, NS(), self.task)
        def authenticate(request, **kwargs):
            self.assertEqual(kwargs, dict(audience=policy.TOOL_AUDIENCE, allowed_kinds=("task_tool",)))
            request.agent_principal = principal
            return principal
        with patch.object(hv, "authenticate_bearer", side_effect=authenticate):
            payload = {"id":1, "jsonrpc":"2.0", "method":"tools/list"}
            response = self.post("mcp/", payload)
            self.assertEqual({t["name"] for t in response.data["result"]["tools"]}, set(policy.READ_TOOLS))
            for method in ("events/subscribe", "server/discover"):
                self.assertEqual(self.post("mcp/", {**payload, "method":method}).status_code, 403)
            for name in ("get_profile", "propose_action", "reply_to_invocation", "get_events_since"):
                response = self.post("mcp/", {**payload, "method":"tools/call", "params":{"name":name}})
                self.assertEqual(response.status_code, 403)
            with patch("agent_runtime.mcp.execute", return_value={"messages":[]}) as execute:
                params = {"name":"read_thread", "arguments":{"resource":CHANNEL,"thread_id":"12.34"}}
                self.assertEqual(self.post("mcp/", {**payload, "method":"tools/call", "params":params}).status_code, 200)
                execute.assert_called_once_with(principal, params["name"], params["arguments"])

    def test_model_rechecks_dedicated_audience_after_upstream(self):
        principal = authentication.AgentPrincipal(self.grant, NS(), self.task)
        with patch.object(authentication, "require_task_principal", return_value=principal) as auth, \
                patch.object(model_proxy, "reserve_budget"), patch.object(model_proxy, "settle_budget"), \
                patch.object(model_proxy, "upstream_completion", return_value={"choices":[]}) as upstream:
            data = {"model":"review-model", "messages":[{"role":"user", "content":"Review"}]}
            response = self.post("model/v1/chat/completions", data)
            self.assertEqual(response.status_code, 200)
            self.assertEqual([c.kwargs["audience"] for c in auth.call_args_list], [policy.MODEL_AUDIENCE]*2)
            auth.side_effect = [principal, PermissionDenied("revoked")]
            response = self.post("model/v1/chat/completions", data)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(upstream.call_count, 2)

    @override_settings(AGENT_RUNTIME_MODEL_NAME="gpt-5.4-mini")
    def test_gpt5_review_tools_use_provider_default_reasoning(self):
        principal = authentication.AgentPrincipal(self.grant, NS(), self.task)
        tool = {"type": "function", "function": {"name": "mcp__mlai_task__read_thread"}}
        data = {"model": "gpt-5.4-mini", "messages": [{"role": "user", "content": "Review"}],
                "reasoning_effort": "medium", "max_completion_tokens": 512}
        with patch.object(authentication, "require_task_principal", return_value=principal), \
                patch.object(model_proxy, "reserve_budget") as reserve, patch.object(model_proxy, "settle_budget"), \
                patch.object(model_proxy, "upstream_completion", return_value={"choices": []}) as upstream:
            for tools in ([tool], []):
                request = {**data, "tools": tools}
                response = self.post("model/v1/chat/completions", request)
                self.assertEqual(response.status_code, 200)
                sent = upstream.call_args.args[0]
                self.assertEqual(sent["tools"], tools)
                self.assertEqual(sent.get("reasoning_effort"), None if tools else "medium")
                self.assertEqual(sent["max_completion_tokens"], 512)
                self.assertEqual(reserve.call_args.args[1:], (
                    model_proxy.prepare_request(request, data["model"])[2], 512))

    @override_settings(AGENT_RUNTIME_MODEL_NAME="gpt-5.4-mini")
    def test_gpt5_budget_matches_exact_completion_cap(self):
        principal = authentication.AgentPrincipal(self.grant, NS(), self.task)
        with patch.object(authentication, "require_task_principal", return_value=principal), \
                patch.object(model_proxy, "reserve_budget") as reserve, patch.object(model_proxy, "settle_budget"), \
                patch.object(model_proxy, "upstream_completion", return_value={"choices": []}) as upstream:
            data = {"model": "gpt-5.4-mini", "messages": [{"role": "user", "content": "Review"}]}
            for cap, expected in [({}, 4096), ({"max_tokens": 101}, 101), ({"max_completion_tokens": 327}, 327)]:
                response = self.post("model/v1/chat/completions", {**data, **cap})
                self.assertEqual(response.status_code, 200)
                payload = upstream.call_args.args[0]
                self.assertNotIn("max_tokens", payload)
                self.assertEqual(payload["max_completion_tokens"], expected)
                self.assertEqual(reserve.call_args.args[2], expected)
            response = self.post("model/v1/chat/completions", {**data, "max_tokens": 1, "max_completion_tokens": 2})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(upstream.call_count, 3)
            self.assertEqual(reserve.call_count, 3)

    def test_only_receipted_answers_can_complete_after_an_actual_read_on_this_lease(self):
        self.task.model_calls, self.task.model_tokens_used = 3, 120
        self.task.save = MagicMock()
        text = "Friday at 6pm [123.45]"
        choice = {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}
        audit = self.enterContext(patch.object(runtime, "audit"))
        for item in [[], [dict(choice, finish_reason="length")], [dict(choice, finish_reason="tool_calls")]]:
            policy.record_answer(self.task, {"choices": item})
        audit.assert_not_called()
        policy.record_answer(self.task, {"choices": [choice]})
        record = audit.call_args.kwargs
        self.assertNotIn(text, repr(record))
        self.assertEqual(record["lease_epoch"], self.task.lease_epoch)
        self.assertEqual(record["call"], self.task.model_calls)
        manager = self.enterContext(patch.object(AgentAuditEvent, "objects"))
        events = manager.filter.return_value
        receipt = events.filter.return_value.order_by.return_value.first
        receipt.return_value = None
        with self.assertRaisesRegex(AgentPermissionDenied, "private_answer_unverified"):
            policy.verified_answer(self.task, "HTTP 400 from provider")
        manager.filter.assert_called_once_with(task=self.task, grant=self.grant, metadata__lease_epoch=5)
        receipt.return_value = NS(pk=12, metadata=record)
        events.filter.return_value.exists.return_value = False
        with self.assertRaises(AgentPermissionDenied):
            policy.verified_answer(self.task, text)
        events.filter.assert_called_with(event_type="tool.called", pk__lt=12, metadata__resource=CHANNEL,
                                        metadata__tool__in=("read_channel", "read_thread", "search_messages"))
        events.filter.return_value.exists.return_value = True
        with self.assertRaises(AgentPermissionDenied):
            policy.verified_answer(self.task, "fabricated reply of the same length")
        self.assertEqual(policy.verified_answer(self.task, "progress\n\n" + text + "\n"), text)
        self.task.model_tokens_used = 0
        with self.assertRaises(AgentPermissionDenied):
            policy.verified_answer(self.task, text)

    def test_template_does_not_execute_model_text(self):
        html = render_to_string("agent_runtime/hermes.html", {"agents":[self.grant], "schedules":True})
        self.assertNotIn("innerHTML", html)
        self.assertIn("item.textContent = text", html)
        self.assertIn("Revoke access", html)
        self.assertNotIn("<details>", html)
        self.grant.scopes = sorted(policy.RECURRING)
        self.assertIn("<details>", render_to_string("agent_runtime/hermes.html", {"agents":[self.grant], "schedules":True}))
