"""Public sender receipts and the signed Slack handoff, with no database or network."""

from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.core import signing
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import slack_delivery as api, slack_views
from core.models import User, SlackFounderAccountLink
from integrations import models, views
from integrations.services.community_bridge import store
from integrations.services import (
    external_connectors as connectors, slack_chat_setup as setup, slack_dm_mirror as dm, slack_owner_inventory,
)

ROOM = "12345678-0000-4000-8000-123456789abc"
CHANNEL, TEAM = "CTEST", "TTEST"
EVENT, KEY, OTHER, TS = "12" * 32, "ab" * 32, "34" * 32, "1234567890.123456"
PATH = "/api/v1/community-chat/slack/delivery/"
HOME = "https://chat.example"
DEST = HOME + "/home?slack=connected&slack_history_days=7&slack_private_channels=1"


@override_settings(MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=TEAM, SLACK_MEMBER_CHANNEL_ALLOWED_IDS="")
class SlackDeliveryTests(SimpleTestCase):
    def setUp(self):
        self.user = User(pk=17, is_active=True)
        self.channel = models.CommunityBridgeChannel(
            pk=6, slack_channel_id=CHANNEL, slack_workspace_id=TEAM, destination_channel_id=ROOM,
            audience="community", destination_platform="buzz", slack_visibility="public",
            mirror_decision="mirror", audience_generation=uuid4(), audience_hash="f" * 64,
        )
        self.actor = dict(kind="member", user_id=17, workspace_id=TEAM, slack_user_id="UTEST", public_key=KEY)
        self.link = models.CommunityBridgeMessageLink(
            channel=self.channel, source_author_id=KEY, destination_channel_id=CHANNEL,
            source_parent_message_id=OTHER, destination_parent_message_id="1234567890.000000",
            destination_message_id=TS, destination_payload={"poster": self.actor},
        )
        self.row = models.CommunityBridgeDelivery(
            channel=self.channel, source_parent_message_id=OTHER, delivery_type="create",
            status="completed", completed_at=timezone.now(),
            payload=dict(source_author_id=KEY, source_message_id=EVENT, source_channel_id=ROOM, delivery_type="create"),
        )
        self.stamp()
        def mock(obj, name, **kwargs):
            return self.enterContext(patch.object(obj, name, **kwargs))
        self.verified = mock(api, "member_device_key_allowed", return_value=True)
        self.private = mock(models.SlackDmMirrorConversation, "objects").filter.return_value.exists
        self.private.return_value = False
        self.rooms = mock(models.CommunityBridgeChannel, "objects").filter
        self.rooms.return_value = [self.channel]
        self.creates = mock(models.CommunityBridgeDelivery, "objects").filter
        self.creates.return_value = [self.row]
        self.links = mock(models.CommunityBridgeMessageLink, "objects").filter
        self.links.return_value.first.return_value = self.link
        mock(api.CommunityChatScopedThrottle, "allow_request", return_value=True)

    def stamp(self):
        wire = {"method": "chat_postMessage",
                "kwargs": {"channel": CHANNEL, "client_msg_id": "client",
                           "thread_ts": self.link.destination_parent_message_id},
                "reaction": "", "parent": self.link.destination_parent_message_id,
                "text_hash": api.member_delivery.text_hash("A reply")}
        command = {"version": 1, "wire": wire, "actor": self.actor}
        if self.channel.audience == "members":
            command["scope"] = api.member_delivery.scope_for(self.channel)
            self.row.payload[api.member_delivery.MEMBER_STAMP] = command
        else:
            command["mapping"] = api.member_delivery._identity(self.channel)
            self.row.payload[api.community_delivery.MEMBER_STAMP] = command
        self.attempt = {
            "status": "acknowledged", "command_hash": api.member_attempts.command_hash(command),
            "receipt": dict(version=1, channel=CHANNEL, ts=TS, operation="create", actor_verified=True,
                            outcome="accepted", text_hash=wire["text_hash"], client_msg_id="client"),
        }
        self.row.payload[api.member_attempts.ATTEMPT_KEY] = self.attempt

    def get(self, query=None, *, signed_in=True):
        request = APIRequestFactory().get(PATH, query or {"channel_id": ROOM, "buzz_event_id": EVENT})
        if signed_in:
            force_authenticate(request, user=self.user)
            request.community_chat_public_key = KEY
        return resolve(PATH).func(request)

    def test_reply_receipt_is_sender_scoped_and_uses_only_the_actual_slack_coordinate(self):
        response = self.get()
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response.data, {
            "status": "delivered", "slack_url": f"https://app.slack.com/client/{TEAM}/{CHANNEL}?message_ts={TS}",
        })
        self.verified.assert_called_once_with(17, KEY)
        self.creates.assert_called_once_with(
            channel=self.channel, source_platform="buzz", source_channel_id=ROOM, source_message_id=EVENT,
            target_platform="slack", target_channel_id=CHANNEL, delivery_type="create", payload__source_author_id=KEY,
        )
        self.actor.update(kind="bot", slack_user_id="UBOT")
        self.stamp()
        self.assertEqual(self.get().data["status"], "delivered")

    @override_settings(SLACK_BRIDGE_BOT_USER_ID="UBOT", MESSAGE_SYNC_SLACK_USER_APP_ID="AMEMBER",
                       MESSAGE_SYNC_SLACK_APP_ID="ABOT")
    def test_real_worker_receipt_and_completion_for_member_and_bridge_bot_replies(self):
        for kind, actor_id, app_id in (("member", "UTEST", "AMEMBER"), ("bot", "UBOT", "ABOT")):
            self.actor.update(kind=kind, slack_user_id=actor_id)
            self.stamp()
            command = self.row.payload[api.community_delivery.MEMBER_STAMP]
            wire = command["wire"]
            response = {
                "ok": True, "channel": CHANNEL, "ts": TS,
                "message": {"user": actor_id, "app_id": app_id, "bot_id": "BTEST", "ts": TS,
                            "text": "A reply", "client_msg_id": "client", "thread_ts": wire["parent"]},
            }
            fact = api.member_attempts.receipt(response, self.channel, self.actor, wire, "create")
            self.assertTrue(fact["actor_verified"])
            self.attempt["receipt"] = fact
            with patch.object(store, "complete_create_delivery") as finish:
                api.member_delivery._finish_slack(
                    self.row, self.channel, self.actor, wire, response, verified_receipt=fact,
                )
            saved = dict(finish.call_args.kwargs)
            saved.pop("delivery_id")
            self.links.return_value.first.return_value = models.CommunityBridgeMessageLink(
                channel=self.channel, source_author_id=KEY, source_parent_message_id=OTHER, **saved,
            )
            self.assertEqual(self.get().data["status"], "delivered")

    def test_unknown_for_foreign_missing_ambiguous_revoked_or_private_events(self):
        self.verified.return_value = False
        self.assertEqual(self.get().data, {"status": "unknown"})
        self.rooms.assert_not_called()
        self.verified.return_value = True
        self.private.return_value = True
        self.assertEqual(self.get().data, {"status": "unknown"})
        self.creates.assert_not_called()
        self.private.return_value = False
        for rows in ([], [self.row, self.row]):
            self.creates.return_value = rows
            self.assertEqual(self.get().data, {"status": "unknown"})
        self.creates.return_value = [self.row]
        self.row.payload["source_author_id"] = OTHER
        self.assertEqual(self.get().data, {"status": "unknown"})
        self.links.assert_not_called()

    def test_requires_a_current_members_room_and_actor(self):
        self.channel.audience = "members"
        self.row.payload.pop(api.community_delivery.MEMBER_STAMP)
        self.stamp()
        with patch.object(models.SlackDmMirrorGrant, "objects"), patch.object(api, "member_channel_room_id") as room:
            room.return_value = None
            self.assertEqual(self.get().data, {"status": "unknown"})
            room.return_value = ROOM
            self.assertEqual(self.get().data["status"], "delivered")
            self.actor["user_id"] = 99
            self.stamp()
            self.assertEqual(self.get().data, {"status": "unknown"})

    def test_no_link_or_rejection_on_contradictory_or_uncertain_delivery(self):
        self.link.destination_deleted_at = timezone.now()
        self.assertEqual(self.get().data, {"status": "unknown"})
        self.link.destination_deleted_at = None
        for field, value in (("actor_verified", False), ("ts", "1234.1"), ("channel", "COTHER")):
            with patch.dict(self.attempt["receipt"], {field: value}):
                self.assertEqual(self.get().data, {"status": "unknown"})
        self.row.status = "dead"
        self.assertEqual(self.get().data, {"status": "unknown"})
        self.links.return_value.first.return_value = None
        for status in ("armed", "uncertain", "acknowledged"):
            self.row.payload[api.member_attempts.ATTEMPT_KEY] = {"status": status}
            self.assertEqual(self.get().data, {"status": "unknown"})

    def test_pending_retry_and_closed_rejection_reasons(self):
        self.links.return_value.first.return_value = None
        self.row.payload.pop(api.member_attempts.ATTEMPT_KEY)
        for status in ("waiting_parent", "processing", "pending", "failed"):
            self.row.status = status
            self.assertEqual(self.get().data, {"status": "pending"})
        self.row.status = "dead"
        self.assertEqual(self.get().data, {"status": "unknown"})
        self.row.payload[api.community_delivery.ENQUEUE] = {
            "version": 1, "mapping": api.member_delivery._identity(self.channel),
        }
        self.assertEqual(self.get().data, {"status": "unknown"})
        self.row.payload.pop(api.community_delivery.MEMBER_STAMP)
        for error, reason in (
            ("PublicBridgeConsentRequired: Community sender device is no longer current", "device"),
            ("PublicBridgeConsentRequired: Current AI sharing permission is required", "ai_sharing"),
            ("MemberDeliveryUnavailable: not_a_slack_member", "slack_connection"),
            ("private internal detail", "other"),
        ):
            self.row.last_error = error
            self.assertEqual(self.get().data, {"status": "rejected", "reason": reason})

    def test_refuses_anonymous_or_noncanonical_targets_before_lookup(self):
        self.assertEqual(self.get(signed_in=False).status_code, 401)
        for overrides in ({"channel_id": "bad"}, {"buzz_event_id": "q" * 64}, {"public_key": KEY},
                          {"channel_id": [ROOM, ROOM]}):
            self.assertEqual(self.get({"channel_id": ROOM, "buzz_event_id": EVENT, **overrides}).status_code, 400)
        self.verified.assert_not_called()


@override_settings(COMMUNITY_CHAT_FRONTEND_URL=HOME, ALLOWED_HOSTS=["testserver"], MESSAGE_SYNC_SLACK_BOT_WORKSPACE_ID=TEAM)
class SlackSetupTests(SimpleTestCase):
    def setUp(self):
        self.user = User(pk=7, is_active=True)
        self.factory = RequestFactory()
        self.result = self.enterContext(patch.object(setup, "record_result"))

    def test_chat_import_ticket_binds_account_history_inventory_and_session(self):
        request = self.factory.post("/slack/", HTTP_HOST="testserver")
        request.user = self.user
        request.community_chat_account_session = SimpleNamespace(pk=uuid4())
        url = slack_views.SlackDmMirrorView._authorization_url(request, history_days=7)
        launch = self.factory.get(url)
        launch.user = User(pk=99, is_active=True)
        with patch.object(User, "objects") as users, patch.object(views, "build_authorization_url") as build, \
                patch.object(views, "_ensure_django_session_for_user") as login:
            users.filter.return_value.first.return_value = self.user
            build.return_value = "https://slack.com/oauth/v2/authorize"
            self.assertEqual(views.connector_connect(launch, "slack").url, build.return_value)
            users.filter.assert_called_once_with(pk=7, is_active=True)
            self.assertIs(launch.user, self.user)
            self.assertEqual(launch.chat_oauth_context, {
                "flow": setup.FLOW, "slack_session_id": str(request.community_chat_account_session.pk),
            })
            for changed in (DEST.replace("days=7", "days=0"), DEST + "&slack_inventory=1"):
                changed_request = self.factory.get("/", {"next": changed, "ticket": launch.GET["ticket"]})
                changed_request.user = self.user
                self.assertEqual(views.connector_connect(changed_request, "slack").url, setup.error_url("other"))
            login.assert_not_called()
            build.assert_called_once()

    @override_settings(SLACK_CLIENT_ID="test", SLACK_OAUTH_REDIRECT_URI="https://api.example/callback/slack")
    def test_real_signed_return_preserves_history_and_workspace_without_a_website_login(self):
        class Session(dict):
            pass

        ticket = views.mint_connector_connect_ticket(self.user, "slack", next_url=DEST, session_id="test-session")
        request = self.factory.get("/", {"ticket": ticket, "next": DEST})
        request.session = Session()
        with patch.object(User, "objects") as users, patch.object(connectors, "_provider_configuration_error", return_value=None), \
                patch.object(connectors, "local_redirect_uri_problem", return_value=None), \
                patch.object(connectors, "company_for_user_from_request", return_value=(None, True)), \
                patch.object(connectors, "resolve_connector_organization", return_value=None), \
                patch.object(connectors, "current_slack_oauth_generation", return_value=6):
            users.filter.return_value.first.return_value = self.user
            response = views.connector_connect(request, "slack")
        self.assertEqual(urlsplit(response.url).netloc, "slack.com")
        query = parse_qs(urlsplit(response.url).query)
        self.assertEqual(query["team"], [TEAM])
        state = query["state"][0]
        self.assertTrue(setup.import_state(state))
        self.assertFalse(setup.import_state(state + "tampered"))
        with patch.object(connectors.cache, "add", return_value=True):
            payload = connectors._consume_state(request, "slack", state)
        self.assertEqual(payload["next"], DEST)
        self.assertEqual(payload["slack_session_id"], "test-session")
        self.assertEqual(payload["slack_oauth_generation"], 6)
        self.assertEqual(payload["user_id"], self.user.pk)

    def test_device_readiness_is_independent_of_a_personal_slack_grant(self):
        with patch.object(dm.SlackDmMirrorGrant, "objects") as grants, patch.object(dm, "slack_connection_for_user", return_value=None), \
                patch.object(dm.SlackDmMirrorConversation, "objects") as conversations, \
                patch.object(dm.SlackDmMirrorDelivery, "objects") as deliveries, \
                patch.object(dm, "catalog_conversations", side_effect=lambda rows: rows), \
                patch.object(dm.CommunityChatDevice, "objects") as devices, patch.object(setup, "last_error", return_value="device"), \
                patch("integrations.services.slack_chat_catalog.retired_catalog_payload", return_value=[]):
            # Django's dummy backend cannot compile even an empty queryset.
            for manager in (conversations, deliveries):
                empty = manager.none.return_value
                empty.filter.return_value = empty
                empty.count.return_value = 0
                empty.values_list.return_value = []
            links = grants.filter.return_value.select_related.return_value
            links.filter.return_value.order_by.return_value.first.return_value = None
            links.order_by.return_value.first.return_value = None
            devices.filter.return_value.values_list.return_value = [OTHER, KEY]
            payload = dm.status_payload(self.user, authenticated_public_key=KEY)
            self.assertFalse(payload["connected"])
            self.assertTrue(payload["device_verified"])
            self.assertIsNone(payload["identity"]["authenticated_device_active"])
            self.assertEqual(payload["activation_error"], "device")
            devices.filter.return_value.values_list.return_value = [OTHER]
            self.assertFalse(dm.status_payload(self.user, authenticated_public_key=KEY)["device_verified"])

    def callback(self, *, destination=DEST, session=True, error=None, flow=setup.FLOW):
        request = self.factory.get("/callback", {"state": "signed", "code": "testing"})
        request.user = self.user
        state = {"next": destination, "slack_session_id": str(uuid4()), "slack_oauth_generation": 7, "flow": flow}
        with patch.object(connectors, "_consume_state", return_value=state), \
                patch.object(connectors, "resolve_connector_organization", return_value=None), \
                patch.object(setup, "session_current", return_value=session), \
                patch.object(setup, "validate_identity"), \
                patch.object(connectors, "_exchange_slack_code") as exchange, \
                patch.object(connectors, "_store_slack_connection") as store, \
                patch.object(dm, "activate_connection", side_effect=error) as activate, \
                patch.object(slack_owner_inventory, "enabled", return_value=True), \
                patch.object(slack_owner_inventory, "grant_metadata_consent") as inventory:
            result = connectors.complete_oauth_callback(request, "slack")
        return result, exchange, store, activate, inventory

    def test_only_explicit_import_choices_reach_activation(self):
        for days in (7, 30, 0):
            for inventory in (True, False):
                url = DEST.replace("days=7", f"days={days}") + ("&slack_inventory=1" if inventory else "")
                result, _, store, activate, metadata = self.callback(destination=url)
                self.assertEqual(result, url)
                activate.assert_called_once_with(store.return_value, history_days=days, include_private_channels=True)
                self.assertEqual(metadata.called, inventory)
        result, _, _, activate, _ = self.callback(flow="community_chat_delete", destination=HOME + "/?slack_connected=true")
        self.assertEqual(result, HOME + "/?slack_connected=true")
        activate.assert_not_called()
        result, exchange, store, *_ = self.callback(flow=None)
        self.assertEqual(result, setup.error_url("other"))
        exchange.assert_not_called()
        store.assert_not_called()

    def test_failed_activation_and_retired_session_do_not_redirect_to_success(self):
        for error, code in ((dm.SlackSetupError("identity_conflict"), "identity_conflict"),
                            (dm.SlackSetupError("device"), "device"), (RuntimeError("secret"), "other")):
            result, _, _, _, metadata = self.callback(error=error)
            self.assertEqual(result, setup.error_url(code))
            self.result.assert_called_with(7, code)
            metadata.assert_not_called()
        result, exchange, store, _, _ = self.callback(session=False)
        self.assertEqual(result, setup.error_url("device"))
        exchange.assert_not_called()
        store.assert_not_called()

    def test_direct_activation_has_the_same_bounded_errors(self):
        request = SimpleNamespace(data={"history_days": 7}, user=self.user)
        connection = SimpleNamespace(scopes=list(dm.REQUIRED_SCOPES | dm.PUBLIC_UNREAD_SCOPES))
        with patch.object(setup, "validate_connection"), \
                patch.object(slack_views, "slack_connection_for_user", return_value=connection), \
                patch.object(slack_views, "activate_connection", side_effect=dm.SlackSetupError("identity_conflict")):
            response = slack_views.SlackDmMirrorView().post(request)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.data["activation_error"], "identity_conflict")

    def test_no_foreign_slack_identity_or_missing_user_scope(self):
        token = {"team": {"id": TEAM}, "authed_user": {"id": "UTEST", "access_token": "synthetic"}}
        with self.assertRaises(dm.SlackSetupError) as failure:
            setup.validate_identity(self.user, token)
        self.assertEqual(failure.exception.reason, "permissions")
        token["authed_user"]["scope"] = ",".join(dm.REQUIRED_SCOPES)
        with patch.object(models.SlackDmMirrorGrant, "objects") as grants, \
                patch.object(User, "objects") as accounts, patch.object(SlackFounderAccountLink, "objects") as explicit, \
                patch.object(models.CommunityBridgeIdentityLink, "objects") as links:
            explicit.filter.return_value.values_list.return_value.first.return_value = None
            foreign = accounts.filter.return_value.exclude.return_value.exclude.return_value.exclude.return_value
            foreign.exists.return_value = False
            grants.filter.return_value.exclude.return_value.exists.return_value = False
            links.filter.return_value.exclude.return_value.exists.return_value = True
            with self.assertRaises(dm.SlackSetupError) as failure:
                setup.validate_identity(self.user, token)
            self.assertEqual(failure.exception.reason, "identity_conflict")
            links.filter.return_value.exclude.return_value.exists.return_value = False
            setup.validate_identity(self.user, token)
            foreign.exists.return_value = True
            with self.assertRaises(dm.SlackSetupError):
                setup.validate_identity(self.user, token)

    def test_wrong_workspace_is_refused_before_persistence(self):
        token = {"team": {"id": "TOTHER"}, "authed_user": {
            "id": "UOTHER", "access_token": "synthetic", "scope": ",".join(dm.REQUIRED_SCOPES),
        }}
        request = self.factory.get("/callback", {"state": "signed", "code": "testing"})
        request.user = self.user
        with patch.object(connectors, "_consume_state", return_value={"next": DEST, "flow": setup.FLOW}), \
                patch.object(connectors, "resolve_connector_organization", return_value=None), \
                patch.object(connectors, "_exchange_slack_code", return_value=token), \
                patch.object(connectors, "_store_slack_connection") as store:
            url = connectors.complete_oauth_callback(request, "slack")
        self.assertEqual(url, setup.error_url("identity_conflict"))
        store.assert_not_called()

    def test_provider_denial_returns_to_chat_with_no_exchange_or_ambient_user(self):
        state = signing.dumps({"flow": setup.FLOW, "provider": "slack", "next": DEST, "user_id": 7},
                              salt=connectors.CONNECTOR_OAUTH_STATE_SIGNING_SALT)
        request = self.factory.get("/callback", {
            "state": state, "error": "access_denied", "error_description": "private", "code": "testing",
        })
        request.user = User(pk=99)
        with patch.object(User, "objects") as users, patch.object(views, "_consume_state") as consume, \
                patch.object(views, "complete_oauth_callback") as callback:
            users.filter.return_value.first.return_value = self.user
            response = views.connector_callback(request, "slack")
        self.assertEqual(response.url, setup.error_url("other"))
        self.assertIs(request.user, self.user)
        consume.assert_called_once_with(request, "slack", state)
        callback.assert_not_called()
