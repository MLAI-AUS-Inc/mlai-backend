"""A founder comes back from GitHub: every end of that trip leads into MLAI Chat, with one typed reason.

Which repository is their website, and the work that begins then, is tested in ``website_adapter.tests``
(``test_connecting``, ``test_on_github``, ``test_from_before``).
"""
import base64
import json
import time
import uuid
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

from django.core import signing
from django.core.cache import cache
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from community_chat.models import CommunityChatAccountSession
from community_chat.startups import connections
from content_factory.founder_journey_cohort import read_marker
from content_factory.founder_journey_testing import ALL_P1_FLAGS_ON, make_named_legacy_org, make_new_journey_org
from content_factory.models import OrganizationContentConfig
from content_factory.website_models import WebsiteConnection
from integrations import http_client
from integrations.services import github_callback_reasons as reasons
from integrations.services.github_connections import GITHUB_OAUTH_STATE_SALT, build_github_oauth_state
from website_adapter import access, trips
from website_adapter.models import WebsiteJob

FRONTEND = "https://chat.example"
FIXED_ROUTE = FRONTEND + "/my-startup/website?github=state_expired"
COMMON = {
    "CACHES": {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}},
    "COMMUNITY_CHAT_FRONTEND_URL": FRONTEND,
    "DEFAULT_FRONTEND_URL": "https://website.example",
    "CONTENT_FACTORY_FRONTEND_URL": "",
    "GITHUB_OAUTH_CLIENT_ID": "synthetic-client",
    "GITHUB_OAUTH_CLIENT_SECRET": "synthetic-secret",
    "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED": True,
}
SECRET_DESCRIPTION = "synthetic-provider-description-never-shown"
NOT_FROM_CHAT = b"This link to GitHub is no longer valid. Go back to MLAI Chat and start again."
BAD_TICKET = b"This connection link expired or was already used. Start again in MLAI Chat."


def _json(payload, status=200):
    response = MagicMock()
    response.status_code = status
    response.headers = {}
    response.json.return_value = payload
    if status >= 400:
        response.raise_for_status.side_effect = http_client.exceptions.HTTPError(str(status), response=response)
    else:
        response.raise_for_status.return_value = None
    return response


def _query(response):
    return {key: values[0] for key, values in parse_qs(urlsplit(response["Location"]).query).items()}


TOKEN = {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh", "expires_in": 3600}
USER = {"login": "founder", "id": 456}
INSTALLATION = {"id": 77, "account": {"login": "founder", "type": "User"},
                "permissions": {"contents": "write", "pull_requests": "write"}}


def _repo(name, number=4242, *, push=True, admin=False):
    return {"id": number, "full_name": name, "owner": {"login": name.split("/")[0]}, "default_branch": "trunk",
            "permissions": {"push": push, "admin": admin, "pull": True}}


def _repos(*names, push=True):
    return {"repositories": [_repo(name, 4242 + index, push=push) for index, name in enumerate(names)]}


@override_settings(**COMMON, **ALL_P1_FLAGS_ON)
class CallbackReasonTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.client = Client()
        self.new = make_new_journey_org(domain="banksia.studio")
        self.address = "https://" + self.new.organization.domain

    def chat_state(self, built, *, domain=None, return_url=None, native=False):
        company = built.company
        if return_url is None:
            return_url = (f"mlaichat://connections?company_id={company.pk}&provider=github" if native
                          else f"{FRONTEND}/my-startup/website?company_id={company.pk}")
        self.address = "https://" + built.organization.domain
        launch = trips.start(built.organization, built.owner, company.pk, "session", {}, deliberate=True)
        trips.advance(built.organization, built.owner, company.pk, "session", launch)
        return build_github_oauth_state(
            domain=domain or built.organization.domain, slack_user_id=f"user:{built.owner.pk}", return_url=return_url,
            chat_context={**launch, "user_id": built.owner.pk, "chat_company_id": str(company.pk), "chat_session_id": "session",
                          "organization_id": built.organization.pk})

    @contextmanager
    def github(self, *, post=None, get=None, key=None):
        """GitHub's answers to the callback, one after the other. ``key`` is what our own key to the repository does."""
        with ExitStack() as stack:
            stack.enter_context(patch("community_chat.startups.oauth_context.valid_chat_oauth_context", return_value=True))
            stack.enter_context(patch("integrations.services.slack.SlackService.send_dm"))
            stack.enter_context(patch("website_adapter.access.check_write_scope"))
            self.key = stack.enter_context(patch("website_adapter.access.key_for", side_effect=key, return_value=access.Key("a-key", 3600)))
            self.post = stack.enter_context(patch.object(http_client, "post", side_effect=post if isinstance(post, list) else None,
                                                          return_value=post if not isinstance(post, list) else None))
            self.get = stack.enter_context(patch.object(http_client, "request", side_effect=get))
            yield

    def callback(self, params, *, post=None, get=None, key=None):
        post = _json(TOKEN) if post is None else post
        if get is None:
            repo = {**_repo("founder/banksia-studio"), "homepage": self.address, "has_pages": True}
            get = [_json(USER), _json({"installations": [INSTALLATION]}), _json({"repositories": [repo]}),
                   _json({"status": "built", "html_url": self.address, "source": {"branch": "trunk", "path": "/"}})]
        elif len(get) >= 2 and not isinstance(get[1], Exception) and "repositories" in get[1].json.return_value:
            get = [get[0], _json({"installations": [INSTALLATION]}), *get[1:]]
        with self.github(post=post, get=get, key=key):
            return self.client.get(reverse("github_callback"), params)

    def params(self, state, **extra):
        values = {"code": "synthetic-code", "installation_id": "77", "setup_action": "install", "state": state.raw}
        values.update(extra)
        return {key: value for key, value in values.items() if value is not None}

    def assertReason(self, response, reason, built=None):
        built = built or self.new
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(response.get("Content-Type", ""), "text/plain")
        location = response["Location"]
        parts = urlsplit(location)
        self.assertEqual(f"{parts.scheme}://{parts.netloc}{parts.path}", FRONTEND + "/my-startup/website")
        self.assertEqual(_query(response), {"company_id": str(built.company.pk), "github": reason})
        self.assertIn(reason, reasons.REASONS)
        self.assertNotIn(SECRET_DESCRIPTION, location)
        self.assertEqual(response["Cache-Control"], "no-store")

    def assertBegun(self, built, repository="founder/banksia-studio"):
        """The website is theirs, and the work on it waits for a worker."""
        built.config.refresh_from_db()
        site = built.config.website_connection
        self.assertEqual((site.github_repo, site.installation_id, site.branch, site.state), (repository, "77", "trunk", "connected"))
        self.assertEqual((built.config.github_repo, built.config.github_installation_id), (repository, "77"))
        self.assertEqual(list(WebsiteJob.objects.filter(connection=site).values_list("kind", "state")), [("connect", "queued")])


class CallbackBranchTests(CallbackReasonTestBase):
    """Each branch of github_callback returns a typed 302."""

    def test_every_callback_failure_branch_redirects_with_a_reason(self):
        timeout = http_client.exceptions.ConnectionError("offline")
        cases = [
            ("missing code", {"code": None}, None, None, reasons.AUTHORIZATION_FAILED),
            ("cancelled on GitHub", {"code": None, "error": "access_denied", "error_description": SECRET_DESCRIPTION},
             None, None, reasons.CANCELLED),
            ("token exchange offline", {}, [timeout], None, reasons.UNAVAILABLE),
            ("token exchange refused", {}, _json({}, status=401), None, reasons.AUTHORIZATION_FAILED),
            ("provider error", {}, _json({"error": "bad_verification_code", "error_description": SECRET_DESCRIPTION}),
             None, reasons.AUTHORIZATION_FAILED),
            ("no token", {}, _json({"refresh_token": "only"}), None, reasons.AUTHORIZATION_FAILED),
            ("user fetch offline", {}, None, [timeout], reasons.UNAVAILABLE),
            ("user fetch refused", {}, None, [_json({}, status=401)], reasons.AUTHORIZATION_FAILED),
            ("repository access refused", {}, None, [_json(USER), _json({}, status=403)], reasons.REPOSITORY_ACCESS),
            ("repository listing malformed", {}, None, [_json(USER), _json({"repositories": "x"})], reasons.UNAVAILABLE),
            ("no push repository", {}, None, [_json(USER), _json(_repos("founder/banksia-studio", push=False))], reasons.REPOSITORY_ACCESS),
            ("several repositories", {}, None, [_json(USER), _json(_repos("founder/one", "founder/two"))], reasons.MULTIPLE_REPOS),
        ]
        for label, extra, post, get, expected in cases:
            with self.subTest(label):
                cache.clear()
                response = self.callback(self.params(self.chat_state(self.new), **extra), post=post, get=get)
                self.assertReason(response, expected)
        self.assertFalse(WebsiteConnection.objects.exists())

    def test_a_session_revoked_during_repository_lookup_cannot_save_a_grant(self):
        from integrations.models import GitHubInstallation
        params = self.params(self.chat_state(self.new))
        with self.github(post=_json(TOKEN), get=[
                _json(USER), _json({"installations": [INSTALLATION]}), _json(_repos("founder/site"))]), \
                patch("community_chat.startups.oauth_context.valid_chat_oauth_context", side_effect=[True, True, False]):
            response = self.client.get(reverse("github_callback"), params)
        self.assertEqual(response["Location"], FIXED_ROUTE)
        self.assertFalse(GitHubInstallation.objects.filter(user=self.new.owner).exists())
        self.assertFalse(WebsiteConnection.objects.exists())
        self.assertFalse(WebsiteJob.objects.exists())

    def test_a_revocation_during_token_issue_cannot_start_a_private_job(self):
        params = self.params(self.chat_state(self.new))
        repo = {**_repo("founder/site"), "homepage": self.address, "has_pages": True}
        with self.github(post=_json(TOKEN), get=[
                _json(USER), _json({"installations": [INSTALLATION]}), _json({"repositories": [repo]}),
                _json({"status": "built", "html_url": self.address, "source": {"branch": "trunk", "path": "/"}})]), \
                patch("community_chat.startups.oauth_context.valid_chat_oauth_context", side_effect=[True, True, True, False, False]):
            response = self.client.get(reverse("github_callback"), params)
        self.assertEqual(response["Location"], FIXED_ROUTE)
        self.assertFalse(WebsiteConnection.objects.exists())
        self.assertFalse(WebsiteJob.objects.exists())

    def test_what_our_own_key_says_comes_back_too(self):
        for why, expected in ((access.NoAccess("not allowed", ["contents"]), reasons.REPOSITORY_ACCESS),
                              (access.Unavailable("GitHub answered 502"), reasons.UNAVAILABLE)):
            with self.subTest(expected):
                self.assertReason(self.callback(self.params(self.chat_state(self.new)), key=why), expected)
        self.assertFalse(WebsiteConnection.objects.exists())

    def test_success_begins_the_work_and_redirects_connected(self):
        response = self.callback(self.params(self.chat_state(self.new)))
        self.assertReason(response, reasons.CONNECTED)
        self.assertEqual(response["Location"],
                         f"{FRONTEND}/my-startup/website?company_id={self.new.company.pk}&github=connected")
        self.assertBegun(self.new)

    def test_startup_changed(self):
        response = self.callback(self.params(self.chat_state(self.new, domain="moved.example")))
        self.assertReason(response, reasons.STARTUP_CHANGED)

    def test_owned_elsewhere_never_reveals_the_other_owner(self):
        from website_adapter.tests.support import founder, website
        website(founder("other"), repository_id=4242, github_repo="founder/banksia-studio")
        response = self.callback(self.params(self.chat_state(self.new)))
        self.assertReason(response, reasons.OWNED_ELSEWHERE)
        self.assertNotIn("someone-else", response["Location"])
        self.assertEqual(response.content, b"")

    def test_setup_action_request_is_owner_approval_before_the_installation_check(self):
        response = self.callback(self.params(self.chat_state(self.new), setup_action="request",
                                             installation_id=None, code=None))
        self.assertReason(response, reasons.OWNER_APPROVAL_REQUESTED)
        self.post.assert_not_called()

    def test_missing_installation_resolves_from_user_installations(self):
        get = [_json(USER), _json({"installations": [{**INSTALLATION, "id": 11, "account": {"login": "agency"}}, INSTALLATION]}),
               _json({"repositories": [_repo("agency/unrelated", 789)]}),
               _json({"repositories": [{**_repo("founder/banksia-studio"), "homepage": "https://banksia.studio", "has_pages": True}]}),
               _json({"status": "built", "html_url": "https://banksia.studio", "source": {"branch": "trunk", "path": "/"}})]
        response = self.callback(self.params(self.chat_state(self.new), installation_id=None), get=get)
        self.assertReason(response, reasons.CONNECTED)
        urls = [call.args[1] for call in self.get.call_args_list]
        self.assertIn("https://api.github.com/user/installations", urls)
        self.assertIn("https://api.github.com/user/installations/77/repositories", urls)
        self.assertBegun(self.new)

    def test_missing_installation_without_any_gives_no_repo(self):
        get = [_json(USER), _json({"installations": []})]
        response = self.callback(self.params(self.chat_state(self.new), installation_id=None), get=get)
        self.assertReason(response, reasons.NO_REPO)

    def test_the_whole_list_is_read_before_one_is_taken(self):
        first, whole = _repos("founder/banksia-studio"), {"repositories": [_repo("founder/other", 990)]}
        for second, reason in ((_json({**whole, "total_count": 2}), reasons.MULTIPLE_REPOS), (_json({}, status=502), reasons.UNAVAILABLE)):
            with self.subTest(reason):
                response = self.callback(self.params(self.chat_state(self.new)), get=[_json(USER), _json({**first, "total_count": 2}), second])
                self.assertReason(response, reason)
                self.key.assert_not_called()
        self.assertFalse(WebsiteConnection.objects.exists())

    def test_no_branch_returns_text_or_echoes_error_description(self):
        state = self.chat_state(self.new)
        response = self.callback(self.params(state), post=_json({"error": "x", "error_description": SECRET_DESCRIPTION}))
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(SECRET_DESCRIPTION.encode(), response.content)
        self.assertNotIn(SECRET_DESCRIPTION, response["Location"])

    def test_desktop_return_keeps_the_native_link_and_stores_the_reason(self):
        state = self.chat_state(self.new, native=True)
        response = self.callback(self.params(state), get=[_json(USER), _json({}, status=403)])
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"mlaichat://connections?company_id={self.new.company.pk}&provider=github")
        attempt = trips.current(self.new.organization, self.new.owner, self.new.company.pk)
        self.assertEqual(attempt["callbackReason"], reasons.REPOSITORY_ACCESS)
        self.assertTrue(attempt["lastCheckedAt"])
        self.assertIsNone((read_marker(self.new.organization) or {}).get("githubReturn"))

    def test_logs_the_founder_github_callback_line(self):
        with self.assertLogs("integrations.services.github_callback_reasons", level="INFO") as logs:
            self.callback(self.params(self.chat_state(self.new), code=None))
        self.assertIn(f"founder_github_callback org={self.new.organization.pk} reason=authorization_failed", "\n".join(logs.output))


class FromBeforeTests(CallbackReasonTestBase):
    """Startups that were here before this setup come back the same way."""

    def test_a_different_connected_repository_is_never_replaced(self):
        older = make_named_legacy_org("talathrive", domain="banksia-older.studio")
        before = older.config.website_connection_id
        response = self.callback(self.params(self.chat_state(older)),
                                 get=[_json(USER), _json(_repos("founder/banksia-older-studio", "founder/other"))])
        self.assertReason(response, reasons.MULTIPLE_REPOS, older)
        self.key.assert_not_called()
        older.config.refresh_from_db()
        self.assertEqual(older.config.website_connection_id, before)

    def test_what_an_unfinished_older_setup_left_is_in_nobodys_way(self):
        for left in ({"article_template": "# Saved template"}, {"github_repo": "founder/banksia-older-studio"}):
            with self.subTest(left):
                OrganizationContentConfig.objects.all().delete()
                older = make_named_legacy_org("mlai", domain=f"b{uuid.uuid4().hex[:6]}.studio")
                OrganizationContentConfig.objects.update(**{"website_connection": None, "github_repo": None, **left})
                WebsiteConnection.objects.all().delete()
                self.assertReason(self.callback(self.params(self.chat_state(older))), reasons.CONNECTED, older)
                self.assertBegun(older)

    def test_older_page_returns_to_the_fixed_website_route(self):
        """Its address is in what we signed when they left."""
        back = f"{FRONTEND}/my-startup/connections?company_id={self.new.company.pk}&connected=github"
        response = self.callback(self.params(self.chat_state(self.new, return_url=back), code=None))
        self.assertReason(response, reasons.AUTHORIZATION_FAILED)

    def test_an_address_that_is_not_ours_is_never_followed(self):
        """Not even when we signed it ourselves."""
        for away in ("https://evil.example/my-startup/website", "//evil.example", "javascript:alert(1)"):
            with self.subTest(away):
                state = self.chat_state(self.new, return_url=away)
                self.assertReason(self.callback(self.params(state, code=None)), reasons.AUTHORIZATION_FAILED)


class BadChatStateTests(CallbackReasonTestBase):
    """A bad Chat-shaped state goes only to the fixed route; nothing in it is used."""

    def _unsigned(self):
        payload = {"nonce": "n", "type": "org", "domain": "banksia.studio", "return_url": "https://chat.example/evil",
                   "chat_context": {"chat_company_id": str(self.new.company.pk), "chat_session_id": "s", "user_id": self.new.owner.pk}}
        return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")

    def _expired(self, *, native=False):
        with patch("time.time", return_value=time.time() - 7200):
            return self.chat_state(self.new, native=native).raw

    def test_unsigned_tampered_expired_and_replayed_states_use_only_the_fixed_route(self):
        replayed = self.chat_state(self.new)
        self.callback(self.params(replayed))
        tampered = self.chat_state(self.new).raw
        cases = {
            "unsigned": self._unsigned(),
            "tampered": tampered[:-2] + ("aa" if not tampered.endswith("aa") else "bb"),
            "expired": self._expired(),
            "expired native": self._expired(native=True),
            "replayed": replayed.raw,
        }
        for label, raw in cases.items():
            with self.subTest(label):
                response = self.callback({"code": "c", "installation_id": "77", "state": raw})
                self.assertEqual((response.status_code, response.content, response["Location"]), (302, b"", FIXED_ROUTE))
                self.post.assert_not_called()
        self.assertIsNone((read_marker(self.new.organization) or {}).get("githubReturn"))

    def test_revoked_chat_session_uses_the_fixed_route(self):
        state = self.chat_state(self.new)
        with self.github(post=_json(TOKEN), get=[]), \
                patch("community_chat.startups.oauth_context.valid_chat_oauth_context", return_value=False):
            response = self.client.get(reverse("github_callback"), self.params(state))
        self.assertEqual(response["Location"], FIXED_ROUTE)

    def test_a_state_older_than_ten_minutes_still_works(self):
        with patch("time.time", return_value=time.time() - 50 * 60):
            state = self.chat_state(self.new)
        self.assertReason(self.callback(self.params(state)), reasons.CONNECTED)

    def test_who_did_not_start_in_chat_reads_where_to_start(self):
        for label, state in {"missing": {}, "malformed": {"state": "invalid::state"},
                             "of something else": {"state": "eyJub3QiOiJjaGF0In0:abc:def"}}.items():
            with self.subTest(label):
                response = self.callback({"code": "c", "installation_id": "77", **state})
                self.assertEqual((response.status_code, response.content), (400, NOT_FROM_CHAT))
                self.post.assert_not_called()

    def test_shape_check_is_only_a_classification(self):
        self.assertTrue(reasons.is_chat_shaped_state(self.chat_state(self.new).raw))
        self.assertTrue(reasons.is_chat_shaped_state(self._unsigned()))
        plain = build_github_oauth_state(domain="banksia.studio", slack_user_id="U1")
        self.assertFalse(reasons.is_chat_shaped_state(plain.raw))
        self.assertFalse(reasons.is_chat_shaped_state("U1::nonce::job"))
        self.assertFalse(reasons.is_chat_shaped_state("x" * 9000))


class ConnectBrowserTests(CallbackReasonTestBase):
    """The way from the app to GitHub: a browser opens it once, and when it can't go there it comes back with a reason."""

    def session_for(self, user):
        now = timezone.now()
        return CommunityChatAccountSession.objects.create(
            user=user, public_key="k" * 64, installation_id=uuid.uuid4(), client_id="client", origin=FRONTEND,
            platform="web", access_token_hash=uuid.uuid4().hex, refresh_token_hash=uuid.uuid4().hex,
            auth_version=user.auth_version, access_expires_at=now + timedelta(hours=1), expires_at=now + timedelta(days=1))

    def ticket(self, built, *, provider="github", return_to=None, age=0):
        session = self.session_for(built.owner)
        launch = trips.start(built.organization, built.owner, built.company.pk, session.pk, {}, deliberate=True) if (
            provider == "github" and not built.organization.domain.endswith(".invalid")) else {}
        with patch("time.time", return_value=time.time() - age):
            return signing.dumps({**launch, "uid": built.owner.pk, "company": str(built.company.pk), "session": str(session.pk),
                                  "provider": provider, "return_to": return_to, "nonce": uuid.uuid4().hex}, salt=connections.SALT)

    def browse(self, ticket):
        return connections.connect_browser(RequestFactory().get("/connect/browser/", {"ticket": ticket}))

    def press(self, built, **data):
        """Connect GitHub in an app."""
        view = connections.ConnectView()
        view.company = built.company
        return view.post(Obj(user=built.owner, auth=self.session_for(built.owner), data=data,
                             build_absolute_uri=lambda path: "https://api.example" + path), "github")

    def test_everybody_returns_to_the_website_page(self):
        website = f"{FRONTEND}/my-startup/website?company_id={self.new.company.pk}"
        older = f"{FRONTEND}/my-startup/onboarding?step=repository&company_id={self.new.company.pk}"
        for label, data in {"today's apps": {}, "an app that still names an older page": {"returnUrl": older, "return_url": older}}.items():
            with self.subTest(label):
                way = self.press(self.new, **data)
                response = self.browse(_query({"Location": way.data["authorizationUrl"]})["ticket"])
                self.assertEqual((response.status_code, response["Cache-Control"]), (302, "no-store"))
                self.assertEqual(signing.loads(_query(response)["state"], salt=GITHUB_OAUTH_STATE_SALT)["return_url"], website)

    def test_generic_connection_can_sign_in_but_never_select_a_website(self):
        from integrations.models import GitHubInstallation
        way = self.press(self.new)
        response = self.browse(_query({"Location": way.data["authorizationUrl"]})["ticket"])
        state = _query(response)["state"]
        self.assertReason(self.callback({"state": state, "code": "synthetic", "installation_id": "77"}),
                          reasons.MULTIPLE_REPOS)
        self.assertTrue(GitHubInstallation.objects.filter(user=self.new.owner, installation_id="77").exists())
        self.assertFalse(WebsiteConnection.objects.exists())
        self.assertFalse(WebsiteJob.objects.exists())
        self.key.assert_not_called()

    @override_settings(WEBSITE_GITHUB_CONNECTION_V1=True)
    def test_return_intent_is_bounded_and_never_travels_in_the_ticket(self):
        from website_adapter import authority
        base = {"version": 1, "requestId": "one", "expectedTargetRevision": authority.target_revision(self.new.organization)}
        for invalid in ({"returnIntent": {"kind": "article", "articleId": "invalid"}},
                        {"returnIntent": {"kind": "website", "url": "https://elsewhere.example"}},
                        {"returnUrl": "https://elsewhere.example"}, {"version": True}, {"companyId": str(uuid.uuid4())}):
            self.assertEqual(self.press(self.new, **{**base, **invalid}).status_code, 400)
        launch = self.press(self.new, returnIntent={"kind": "articles"}, **base)
        self.assertEqual(set(launch.data), {"authorizationUrl", "attemptId"})
        ticket = _query({"Location": launch.data["authorizationUrl"]})["ticket"]
        data = signing.loads(ticket, salt=connections.SALT)
        self.assertEqual(data["attempt_id"], launch.data["attemptId"])
        self.assertNotIn("articles", str(data))
        provider = self.browse(ticket)
        context = signing.loads(_query(provider)["state"], salt=GITHUB_OAUTH_STATE_SALT)["chat_context"]
        self.assertNotIn("articles", str(context))
        self.assertEqual(trips.current(self.new.organization, self.new.owner)["returnIntent"], {"kind": "articles"})

    def test_unavailable_branches_redirect(self):
        with override_settings(GITHUB_OAUTH_CLIENT_ID=""):
            response = self.browse(self.ticket(self.new))
        self.assertReason(response, reasons.UNAVAILABLE)
        with override_settings(COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED=False):
            response = self.browse(self.ticket(self.new))
        self.assertReason(response, reasons.UNAVAILABLE)

    def test_bad_ticket_uses_only_the_fixed_route(self):
        used = self.ticket(self.new)
        self.browse(used)
        revoked = self.ticket(self.new)
        CommunityChatAccountSession.objects.filter(pk=signing.loads(revoked, salt=connections.SALT)["session"]).delete()
        for label, raw in {"replayed": used, "expired": self.ticket(self.new, age=3600), "revoked session": revoked}.items():
            with self.subTest(label):
                response = self.browse(raw)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], FIXED_ROUTE)
        for label, raw in {"tampered": used[:-2] + "zz", "no ticket at all": "not-a-ticket",
                           "tampered, for another source": self.ticket(self.new, provider="gmail")[:-2] + "zz"}.items():
            with self.subTest(label):
                response = self.browse(raw)
                self.assertEqual((response.status_code, response.content), (400, BAD_TICKET))

    def test_no_website_mints_no_state(self):
        placeholder = make_new_journey_org(domain=f"startup-{uuid.uuid4().hex[:8]}.invalid")
        with patch("integrations.services.github_connections.build_github_oauth_state") as build:
            response = self.browse(self.ticket(placeholder))
        self.assertReason(response, reasons.NO_WEBSITE, placeholder)
        build.assert_not_called()

    def test_desktop_handoff_failure_keeps_the_native_link(self):
        with override_settings(GITHUB_OAUTH_CLIENT_ID=""):
            response = self.browse(self.ticket(self.new, return_to="mobile"))
        self.assertEqual(response["Location"], f"mlaichat://connections?company_id={self.new.company.pk}&provider=github")
        self.assertEqual(trips.last(self.new.organization, self.new.owner), reasons.UNAVAILABLE)

    def test_connect_view_refuses_a_startup_without_a_website(self):
        response = self.press(make_new_journey_org(domain=f"startup-{uuid.uuid4().hex[:8]}.invalid"))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data, {"detail": "Add your website before connecting GitHub.", "reason": "no_website"})
        self.assertEqual(self.press(self.new).status_code, 200)


class MatchingTests(SimpleTestCase):
    """Which repositories are called like the website's address."""

    def names(self, domain, *repositories):
        return [each["full_name"] for each in reasons.domain_matches(domain, repositories)]

    def test_exact_and_hyphenated_names_match_the_full_domain(self):
        for name in ("acme/banksia.studio", "acme/banksia-studio", "acme/BanksiaStudio"):
            with self.subTest(name):
                self.assertEqual(self.names("banksia.studio", _repo(name), _repo("acme/other")), [name])

    def test_first_label_only_for_two_label_domains(self):
        self.assertEqual(self.names("banksia.studio", _repo("acme/banksia"), _repo("acme/other")), ["acme/banksia"])
        self.assertEqual(self.names("banksia.com.au", _repo("acme/banksia"), _repo("acme/other")), [])
        self.assertEqual(self.names("banksia.com.au", _repo("acme/banksia-com-au"), _repo("acme/other")), ["acme/banksia-com-au"])

    def test_read_only_repositories_are_never_candidates(self):
        there = [_repo("acme/banksia-studio", push=False), _repo("acme/site", admin=True, push=False), {"full_name": "no-owner"}, None]
        self.assertEqual(self.names("banksia.studio", *there), [])
        self.assertEqual([each["full_name"] for each in reasons.push_candidates(there)], ["acme/site"])

    def test_two_of_one_name_both_match(self):
        self.assertEqual(self.names("banksia.studio", _repo("a/banksia"), _repo("b/banksia")), ["a/banksia", "b/banksia"])


@override_settings(**COMMON)
class FixedReturns(SimpleTestCase):
    def test_every_outcome_uses_only_the_matching_platform_url(self):
        company_id = str(uuid.uuid4())
        self.assertEqual(len(reasons.REASONS), 12)
        for reason in reasons.REASONS:
            for mode in (None, "mobile", "desktop-dev"):
                url = reasons.chat_return_url(company_id=company_id, return_to=mode)
                response = reasons.redirect_with_reason(reason, organization=None, company_id=company_id, return_url=url)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response["Location"], url if mode else f"{url}&github={reason}")
            for untrusted in (reasons.chat_return_url(company_id=uuid.uuid4(), return_to="mobile"),
                              "https://chat.example/other?code=example", "https://elsewhere.example"):
                response = reasons.redirect_with_reason(reason, organization=None, company_id=company_id, return_url=untrusted)
                self.assertEqual(response["Location"], f"{FRONTEND}/my-startup/website?company_id={company_id}&github={reason}")
