"""Exercise the Chat facade at HTTP dispatch without database/network access."""
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

from django.http import Http404
from django.test import SimpleTestCase
from django.urls import resolve, Resolver404
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import my_startup_views as views
from founder_tools.my_startup.api import MyStartupAuthentication
from community_chat.throttles import StartupScopedThrottle

COMPANY = "12345678-1234-1234-1234-123456789abc"
OTHER = "abcdefab-1234-1234-1234-123456789abc"


class MyStartupFacadeTests(SimpleTestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.user = Obj(pk=7, id=7, is_authenticated=True)
        self.company = Obj(pk=COMPANY, organization_id=2, organization=Obj(pk=2, domain="owned.test"))
        self.company_scope = self.enterContext(patch.object(views.membership, "companies_for_user"))
        for target, value in (("get_object_or_404", self.company), ("user_may_use_organization", True)):
            patcher = patch.object(views, target, return_value=value)
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch.object(views.VibeRaisingCompany.objects, "select_related")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch.object(StartupScopedThrottle, "allow_request", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, view, *, method="get", data=None, query=None, authenticated=True, **kwargs):
        url = "/?company_id=" + (COMPANY if query is None else query)
        request = getattr(self.factory, method)(url, data=data or {}, format="json")
        if authenticated:
            force_authenticate(request, user=self.user, token=Obj(pk="chat-session"))
        return view.as_view()(request, **kwargs)

    def test_authenticated_bootstrap_uses_explicit_company_and_private_cache(self):
        with patch.object(views.marketing.VibeMarketingBootstrapView, "get", return_value=Response({"ok": True})):
            response = self.call(views.BootstrapView)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.company_scope.assert_called_with(self.user)
        self.get_object_or_404.assert_called_with(self.company_scope.return_value, pk=COMPANY)
        self.assertEqual(views.BootstrapView.authentication_classes, (MyStartupAuthentication,))

    def test_missing_auth_or_company_and_conflicting_body_scope_fail_closed(self):
        with patch.object(views.marketing.VibeMarketingSettingsView, "put") as save:
            self.assertEqual(self.call(views.SettingsView, method="put", authenticated=False).status_code, 401)
            self.assertEqual(self.call(views.SettingsView, method="put", data={"companyId": OTHER}).status_code, 400)
            request = self.factory.get("/")
            force_authenticate(request, self.user)
            self.assertEqual(views.BootstrapView.as_view()(request).status_code, 400)
        save.assert_not_called()

    def test_unowned_company_or_unowned_organization_never_reaches_mutation(self):
        with patch.object(views.founder.FounderToolsCompanyView, "post") as save:
            self.get_object_or_404.side_effect = Http404
            self.assertEqual(self.call(views.CompaniesView, method="post", data={"companyId": COMPANY, "name": "Changed"}).status_code, 404)
            self.get_object_or_404.side_effect = None
            self.user_may_use_organization.return_value = False
            self.assertEqual(self.call(views.CompaniesView, method="post", data={"name": "Changed"}).status_code, 404)
        save.assert_not_called()

    def test_wallet_activity_is_a_private_account_read(self):
        cls = resolve("/api/v1/my-startup/points/me/activity/").func.view_class
        self.assertEqual(cls.authentication_classes, (MyStartupAuthentication,))
        with patch.object(views, "wallet_activity", return_value={"results": [], "next_cursor": None}) as page:
            self.assertIn(self.call(cls, authenticated=False).status_code, (401, 403))
            response = self.call(cls, data={"user_id": 8, "filter": "spent", "cursor": "next"}, query="")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Cache-Control"], "private, no-store")
            page.assert_called_once_with(self.user, scope="spent", cursor="next")
            self.company_scope.assert_not_called()
            self.assertEqual(self.call(cls, method="post", query="").status_code, 405)

    def test_wallet_activity_rejects_foreign_company_hints_before_reading_the_ledger(self):
        self.get_object_or_404.side_effect = Http404
        with patch.object(views, "wallet_activity") as page:
            response = self.call(views.PointsActivityView, query=OTHER)
            self.assertEqual(response.status_code, 404)
            page.assert_not_called()

    def test_account_read_survives_a_foreign_selection_without_company_lookup(self):
        self.get_object_or_404.side_effect = Http404
        with patch.object(views.CurrentUserView, "get", return_value=Response({"id": 7})):
            response = self.call(views.AccountView)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.call(views.AccountView, authenticated=False).status_code, 401)
        self.get_object_or_404.assert_not_called()
        self.user_may_use_organization.assert_not_called()

    def test_creation_has_no_selected_company_and_requires_draft_research(self):
        with patch.object(views.marketing.VibeMarketingAutofillView, "post", return_value=Response({"runId": "r"})) as research:
            response = self.call(views.ResearchView, method="post", data={"createNew": True, "draftOnly": True})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.call(views.ResearchView, method="post").status_code, 400)
            request = self.factory.post("/", {"createNew": True, "draftOnly": True}, format="json")
            force_authenticate(request, self.user)
            self.assertEqual(views.ResearchView.as_view()(request).status_code, 200)
            research.assert_called_once()

    def test_profile_and_preferences_cannot_bypass_repository_selection(self):
        with patch.object(views.founder.FounderToolsCompanyView, "post") as save:
            for field in ({"githubRepo": "x/y"}, {"articleDeliveryMode": "publish_code"}, {"dailyDiscoveryEnabled": True}):
                self.assertEqual(self.call(views.CompaniesView, method="post", data={"name": "Acme", **field}).status_code, 400)
            save.assert_not_called()
        with patch.object(views.marketing.VibeMarketingSettingsView, "put") as save:
            self.assertEqual(self.call(views.SettingsView, method="put", data={"githubRepo": "x/y"}).status_code, 400)
            save.assert_not_called()

    def test_a_run_is_stopped_only_for_the_startup_it_belongs_to(self):
        context = Obj(organization=self.company.organization, company=self.company)
        run = Obj(pk=9, run_id="run-1", workflow="article_generation")
        for owned, expected in ((True, 202), (False, 404)):
            with self.subTest(owned=owned), \
                    patch.object(views.marketing, "_resolve_context_or_response", return_value=(context, None)), \
                    patch.object(views.marketing, "get_object_or_404", return_value=run), \
                    patch.object(views.marketing, "_run_belongs_to_context", return_value=owned), \
                    patch.object(views.marketing, "cancel_run", return_value=Response({"status": "cancelled"}, status=202)) as cancel:
                self.assertEqual(self.call(views.CancelRunView, method="post", run_id=run.run_id).status_code, expected)
                if owned:
                    cancel.assert_called_once_with(user=self.user, context=context, run=run, data={})
                else:
                    cancel.assert_not_called()

    def test_the_way_to_github_is_a_signed_ticket_for_this_founder_and_startup(self):
        from urllib.parse import parse_qs, urlsplit
        from django.core import signing
        from community_chat.startups import connections
        from website_adapter import founder_views as website
        with patch.object(website.trips, "begins") as begins:
            for asked, existing in (({}, False), ({"existing_installation": True, "githubRepo": "other/unrelated"}, True)):
                response = self.call(website.GitHubView, method="post", data=asked)
                self.assertEqual(response.status_code, 200)
                ticket = parse_qs(urlsplit(response.data["authorizationUrl"]).query)["ticket"][0]
                data = signing.loads(ticket, salt=connections.SALT)
                self.assertEqual((data["uid"], data["company"], data["session"], data["provider"]),
                                 (7, COMPANY, "chat-session", "github"))
                self.assertIs(data.get("existing_installation", False), existing)
                self.assertNotIn("unrelated", str(data))  # Which repository it is comes from GitHub, never from the app.
                begins.assert_called_with(self.company.organization)

    def test_existing_installation_uses_the_same_chat_state_and_default_callback(self):
        from urllib.parse import parse_qs, urlsplit
        from community_chat.startups import connections
        from integrations.services import github_connections as github
        ticket = {"uid": 7, "company": COMPANY, "session": "chat-session", "provider": "github"}
        with self.settings(GITHUB_OAUTH_CLIENT_ID="public-id", GITHUB_OAUTH_CLIENT_SECRET="synthetic",
                           COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test"), \
             patch.object(connections, "consume_ticket", return_value=ticket), \
             patch.object(connections, "enabled", return_value=True), \
             patch.object(connections.CommunityChatAccountSession.objects, "select_related") as sessions, \
             patch.object(connections, "_valid_session", return_value=True), \
             patch.object(connections, "companies_for_user") as companies, \
             patch("founder_tools.services.ensure_company_organization", return_value=self.company.organization), \
             patch("founder_tools.services.founder_actor_id_for_user", return_value="user:7"), \
             patch.object(github, "build_github_oauth_state", return_value=Obj(raw="signed+/=state")) as state:
            sessions.return_value.filter.return_value.first.return_value = Obj(pk="chat-session", user=self.user)
            companies.return_value.get.return_value = self.company
            for existing in (False, True):
                ticket["existing_installation"] = existing
                response = connections.connect_browser(self.factory.get("/?ticket=test&existing_installation=true"))
                target = urlsplit(response["Location"])
                self.assertEqual(target.netloc, "github.com")
                self.assertEqual(target.path, "/login/oauth/authorize" if existing else "/apps/mlai-tools/installations/new")
                expected = {"state": ["signed+/=state"]}
                if existing:
                    expected["client_id"] = ["public-id"]
                self.assertEqual(parse_qs(target.query), expected)
                context = state.call_args.kwargs["chat_context"]
                self.assertEqual(context["chat_company_id"], COMPANY)
                self.assertEqual(context.get("existing_installation") is True, existing)
                self.assertEqual(state.call_args.kwargs["return_url"],
                                 f"https://chat.example.test/my-startup/website?company_id={COMPANY}")
                self.assertEqual(response["Referrer-Policy"], "no-referrer")

    def test_narrow_url_allowlist_excludes_admin_worker_and_arbitrary_actions(self):
        for suffix in ("vibe-marketing/company/avatar/", "website/repositories",
                       "founder-tools/profile/", "vibe-marketing/runs/run-1/cancel/"):
            match = resolve("/api/v1/my-startup/" + suffix)
            self.assertTrue(issubclass(match.func.view_class, views.MyStartupAccess))
        for suffix in ("points/admin/award/", "vibe-marketing/admin/usage/", "vibe-marketing/runs/run-1/arbitrary-action/"):
            with self.assertRaises(Resolver404):
                resolve("/" + suffix, urlconf="community_chat.my_startup_urls")

    def test_article_preferences_and_sources_routes_resolve_to_scoped_facades(self):
        routes = {
            "vibe-marketing/notifications/channels": views.NotificationChannelsView,
            f"vibe-marketing/notifications/channels/{OTHER}": views.NotificationChannelView,
            f"vibe-marketing/notifications/channels/{OTHER}/verify": views.VerifyNotificationChannelView,
            f"vibe-marketing/notifications/channels/{OTHER}/resend": views.ResendNotificationChannelView,
            "vibe-marketing/learned-rules": views.LearnedRulesView,
            "vibe-marketing/learned-rules/42": views.LearnedRuleView,
            "integrations/sources/status": views.SourcesStatusView,
        }
        for route, expected in routes.items():
            for slash in ("", "/"):
                with self.subTest(route=route, slash=slash):
                    actual = resolve("/api/v1/my-startup/" + route + slash).func.view_class
                    self.assertIs(actual, expected)
                    self.assertEqual(actual.authentication_classes, (MyStartupAuthentication,))
                    self.assertTrue(actual.requires_company)

    def test_foreign_notification_channel_cannot_be_verified_removed_or_toggled(self):
        context = Obj(organization=self.company.organization)
        with patch.object(views.notifications, "_resolve_context_or_response", return_value=(context, None)), \
             patch.object(views.notifications, "_channel_or_none", return_value=None) as channel, \
             patch.object(views.notifications, "verify_whatsapp_otp") as verify, \
             patch.object(views.notifications, "deactivate_channel") as remove, \
             patch.object(views.notifications, "send_whatsapp_otp") as send:
            for view, method in ((views.VerifyNotificationChannelView, "post"),
                                 (views.ResendNotificationChannelView, "post"),
                                 (views.NotificationChannelView, "delete"),
                                 (views.NotificationChannelView, "patch")):
                with self.subTest(view=view.__name__, method=method):
                    response = self.call(view, method=method, data={"code": "123456", "deliveryEnabled": True}, channel_id=OTHER)
                    self.assertEqual(response.status_code, 404)
                    channel.assert_called_with(self.company.organization, OTHER)
            verify.assert_not_called()
            remove.assert_not_called()
            send.assert_not_called()

    def test_notification_create_is_authenticated_and_scoped_before_provider_effects(self):
        with patch.object(views.notifications, "_resolve_context_or_response", return_value=(Obj(organization=self.company.organization), None)), \
             patch.object(views.notifications, "initiate_email_channel", return_value=Obj()) as create, \
             patch.object(views.notifications, "serialize_channel", return_value={"id": OTHER}), \
             patch.object(views.notifications, "_org_automation", return_value=None):
            self.assertEqual(self.call(views.NotificationChannelsView, method="post", data={"channelType": "email"}, authenticated=False).status_code, 401)
            create.assert_not_called()
            response = self.call(views.NotificationChannelsView, method="post", data={"channelType": "email"})
            self.assertEqual(response.status_code, 200)
            create.assert_called_once_with(organization=self.company.organization, user=self.user, route_id="")

    def test_learned_rule_retraction_is_selected_organization_scoped(self):
        with patch.object(views.marketing, "_resolve_context_or_response", return_value=(Obj(organization=self.company.organization), None)), \
             patch.object(views.marketing.ContentFactoryHealingRecord.objects, "filter") as records:
            records.return_value.first.return_value = None
            response = self.call(views.LearnedRuleView, method="delete", rule_id=42)
        self.assertEqual(response.status_code, 404)
        records.assert_called_once_with(domain="owned.test", failure_kind="article_component_feedback", pk=42)

    def test_sources_alias_uses_same_selected_company_projection_as_connections(self):
        with patch("community_chat.startups.views.SourcesView.get", autospec=True,
                   return_value=Response({"sources": [{"provider": "github"}]})) as sources:
            response = self.call(views.SourcesStatusView)
        self.assertEqual(response.status_code, 200)
        self.assertIs(sources.call_args.args[0].company, self.company)
        self.assertEqual(response.data["sources"][0]["provider"], "github")


class ExistingInstallationChoiceTests(SimpleTestCase):
    def test_lookup_failure_preserves_older_callback_copy(self):
        from integrations.services import github_callback_reasons as reasons
        for context, expected in (({}, reasons.NO_REPO), ({"existing_installation": True}, reasons.UNAVAILABLE)):
            callback = reasons.ChatCallback(oauth_state=Obj(chat_context=context))
            self.assertEqual(callback.installation_failure(reasons.UNAVAILABLE), expected)
            self.assertEqual(callback.installation_failure(reasons.MULTIPLE_REPOS), reasons.MULTIPLE_REPOS)

    def test_repeated_fork_names_and_partial_inventory_do_not_choose_the_first_installation(self):
        from integrations.services import github_callback_reasons as reasons
        def response(**fields):
            result = MagicMock()
            result.json.return_value = fields
            return result
        def site(owner):
            return {"full_name": owner + "/banksia-studio", "permissions": {"push": True}}
        installs = response(installations=[{"id": 41}, {"id": 42}])
        first = response(repositories=[site("personal")])
        cases = [
            ([installs, first, response(repositories=[])], ("41", None)),
            ([installs, first, response(repositories=[site("company")])], (None, reasons.MULTIPLE_REPOS)),
            ([installs, first, RuntimeError()], (None, reasons.UNAVAILABLE)),
            ([installs, first, response(repositories=[], total_count=1)], (None, reasons.UNAVAILABLE)),
            ([response(installations=[])], (None, reasons.NO_REPO)),
            ([response(installations=[{"id": 9}])], ("9", None)),
            ([response(installations=[{"id": 41}], total_count=2),
              response(installations=[{"id": 42}], total_count=2), first,
              response(repositories=[site("company")])], (None, reasons.MULTIPLE_REPOS)),
        ]
        for sequence, expected in cases:
            with self.subTest(expected=expected), patch("integrations.http_client.get", side_effect=sequence):
                self.assertEqual(reasons.installation_choice("user-grant", "banksia.studio"), expected)
