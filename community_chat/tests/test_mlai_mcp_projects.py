"""Database-free tests for MLAI Projects MCP tools, OAuth consent, admin toggle, and revocation."""
import hashlib
import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

from coincurve import PrivateKey, PublicKeyXOnly
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from community_chat import admin_projects_mcp, mcp_relay as relay
from community_chat.admin_access import AdminError
from community_chat.admin_views import AdminProjectsMcpGrantView, AdminProjectsMcpView
from community_chat.startups.agent_connections import AgentAuthorizationView, VibeRaisingCompany
from community_chat.throttles import CommunityChatScopedThrottle
from startup_updates.mcp import config, oauth, projects, registry
from startup_updates.mcp.config import PROJECTS_ADMIN_GRANTS_CACHE_KEY, PROJECTS_SCOPES

TEAM = "04d89807-5884-4b0e-83cc-311abf13b648"
COMMUNITY = "7e399ce7-8d85-4970-ad8e-aa13bc3b028c"
PROJECT = "6c62328e-165c-48e9-9d97-f0615d6567cb"
MODULE = "04bb3f6c-5158-4444-9c4e-fa0192c8f734"
LABEL = "11bb3f6c-5158-4444-9c4e-fa0192c8f734"
STATE_BACKLOG = "04935a35-7037-4107-af13-cc2a4745eea6"
ITEM = "44fbd65b-1b02-44c3-a8af-69e037e0ad8f"
ROOT_EVENT_ID = "c" * 64
REQUEST = "8591b71a-afbc-47f2-97c2-bcab1c005ee5"
OWNER = PrivateKey(bytes.fromhex("02" * 32)).public_key.format(compressed=True)[1:].hex()
RELAY_PUBKEY = PrivateKey(bytes.fromhex("03" * 32)).public_key.format(compressed=True)[1:].hex()
ORIGIN = "https://chat.example.test"
API_BASE = "https://api.example.test"
SETTINGS = {
    "MLAI_MCP_ENABLED": True,
    "COMMUNITY_CHAT_STARTUP_UPDATES_ENABLED": True,
    "VALLEY_MCP_PUBLIC_BASE_URL": API_BASE,
    "MLAI_MCP_COMMUNITY_ENABLED": True,
    "MLAI_MCP_COMMUNITY_RELAY_URL": ORIGIN,
    "MLAI_MCP_COMMUNITY_SECRET": "synthetic-projects-delegation-secret-32-bytes",
    "MLAI_MCP_PROJECTS_ENABLED": True,
    "DEBUG": True,
}


def team_resource(role="admin"):
    return {
        "id": TEAM,
        "name": "MLAI Tech",
        "visibility": "private",
        "role": role,
        "ownerPubkey": OWNER,
        "communityId": COMMUNITY,
        "relayUrl": ORIGIN,
    }


def make_principal(scopes=None, role="admin"):
    return Obj(
        user=Obj(pk=7, email="admin@mlai.au", first_name="Callum", last_name="Holt", is_active=True, auth_version=1),
        grant={
            "id": "proj-grant-1",
            "user_id": 7,
            "auth_version": 1,
            "session_id": "session-1",
            "company_id": None,
            "client_id": "client-1",
            "clientName": "Claude",
            "redirectOrigin": "https://claude.ai",
            "resource": API_BASE + "/mcp/mlai",
            "scopes": sorted(scopes or PROJECTS_SCOPES),
            "project_teams": [team_resource(role=role)],
            "createdAt": "2026-12-24T00:00:00+00:00",
            "expiresAt": int(time.time()) + 3600,
            "revoked": False,
        },
    )


def team_state_event():
    return {
        "id": "1" * 64,
        "pubkey": RELAY_PUBKEY,
        "kind": 39100,
        "created_at": 1700000000,
        "tags": [["h", TEAM], ["d", TEAM], ["v", "4"]],
        "content": json.dumps(
            {
                "id": TEAM,
                "identifier": "TECH",
                "version": 4,
                "states": [{"id": STATE_BACKLOG, "name": "Backlog", "type": "backlog", "position": 0}],
                "modules": [{"id": MODULE, "name": "Core", "color": "#2563eb", "project": PROJECT, "archived": False}],
                "labels": [{"id": LABEL, "name": "Backend", "color": "#ef4444", "project": None, "archived": False}],
            }
        ),
    }


def item_state_event():
    return {
        "id": "2" * 64,
        "pubkey": RELAY_PUBKEY,
        "kind": 39102,
        "created_at": 1700000010,
        "tags": [["h", TEAM], ["d", ITEM], ["v", "2"], ["root", ROOT_EVENT_ID]],
        "content": json.dumps(
            {
                "id": ITEM,
                "key": "TECH-1",
                "version": 2,
                "title": "Add Projects MCP",
                "project": PROJECT,
                "state": STATE_BACKLOG,
                "modules": [MODULE],
                "labels": [LABEL],
                "updated_at": 1700000010,
            }
        ),
    }


@override_settings(**SETTINGS)
class ProjectsMcpRelayTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_signed_tracker_event_is_valid_schnorr_with_distinct_actor(self):
        ev = relay.signed_tracker_event(
            "proj-grant-1",
            kind=44002,
            content=json.dumps({"id": ITEM, "title": "Ship it"}),
            team_id=TEAM,
            request_id=REQUEST,
            owner=OWNER,
            client_name="Claude",
        )
        self.assertNotEqual(ev["pubkey"], OWNER)
        serialized = json.dumps(
            [0, ev["pubkey"], ev["created_at"], ev["kind"], ev["tags"], ev["content"]],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        self.assertEqual(hashlib.sha256(serialized).hexdigest(), ev["id"])
        self.assertTrue(PublicKeyXOnly(bytes.fromhex(ev["pubkey"])).verify(bytes.fromhex(ev["sig"]), bytes.fromhex(ev["id"])))
        self.assertIn(["h", TEAM], ev["tags"])
        self.assertIn(["mlai-mcp", OWNER, REQUEST], ev["tags"])
        self.assertIn(["client", "Claude"], ev["tags"])

    def test_validate_project_team_selection_enforces_admin_for_admin_scope(self):
        user = Obj(pk=7)
        session = Obj(pk="s1")
        with patch.object(relay, "consent_project_teams", return_value=[team_resource(role="member")]):
            chosen = relay.validate_project_team_selection(user, session, [TEAM], require_admin=False)
            self.assertEqual(len(chosen), 1)
            with self.assertRaises(PermissionDenied):
                relay.validate_project_team_selection(user, session, [TEAM], require_admin=True)


@override_settings(**SETTINGS)
class ProjectsMcpToolsTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.principal = make_principal()

    def _call(self, name, args, *, relay_side_effect=None, relay_return=None):
        with (
            patch.object(projects, "valid_grant", return_value=self.principal),
            patch.object(relay, "session_for", return_value=(Obj(pk="session-1"), OWNER)),
            patch.object(relay, "request", side_effect=relay_side_effect, return_value=relay_return) as req,
        ):
            result = projects._call_tool(self.principal, name, args)
            return result, req

    def test_get_project_team_uses_team_uuid_d_tag(self):
        res, req = self._call("get_project_team", {"teamId": TEAM}, relay_return=[team_state_event()])
        self.assertEqual(res["team"]["identifier"], "TECH")
        self.assertEqual(req.call_args.kwargs["payload"], [{"kinds": [39100], "#h": [TEAM], "#d": [TEAM], "limit": 5}])

    def test_list_project_items_filters_by_project_and_module(self):
        other_item = item_state_event()
        other_item["id"] = "3" * 64
        other_item["tags"] = [["h", TEAM], ["d", "99999999-1111-4111-8111-111111111111"], ["v", "1"], ["root", "d" * 64]]
        other_item["content"] = json.dumps({"id": "99999999-1111-4111-8111-111111111111", "title": "Other", "project": PROJECT, "modules": []})
        res, _ = self._call(
            "list_project_items",
            {"teamId": TEAM, "projectId": PROJECT, "moduleId": MODULE},
            relay_return=[item_state_event(), other_item],
        )
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], ITEM)

    def test_get_project_item_and_comments_use_bare_uuid_d_tag_and_root_tag(self):
        res, req = self._call("get_project_item", {"teamId": TEAM, "item": ITEM}, relay_return=[item_state_event()])
        self.assertEqual(res["item"]["root"], ROOT_EVENT_ID)
        self.assertEqual(req.call_args.kwargs["payload"], [{"kinds": [39102], "#h": [TEAM], "#d": [ITEM], "limit": 5}])

        comment_ev = {"id": "e" * 64, "pubkey": OWNER, "kind": 9, "created_at": 1700000020, "tags": [["h", TEAM], ["e", ROOT_EVENT_ID, "", "root"]], "content": "Hello"}

        def fake_relay(path, **kwargs):
            flt = kwargs["payload"][0]
            return [item_state_event()] if flt["kinds"] == [39102] else [comment_ev]

        comments_res, _ = self._call("list_project_item_comments", {"teamId": TEAM, "itemId": ITEM}, relay_side_effect=fake_relay)
        self.assertEqual(len(comments_res["comments"]), 1)

    def test_create_project_item_replays_with_live_acl_recheck_and_rejects_mismatch(self):
        def fake_relay(path, **kwargs):
            if path == "/query":
                return [team_state_event()]
            return {"event_id": kwargs["payload"]["id"], "accepted": True, "message": "created:TECH-2"}

        args = {
            "teamId": TEAM,
            "requestId": REQUEST,
            "title": "Build Projects MCP",
            "projectId": PROJECT,
            "stateName": "Backlog",
            "priority": 2,
            "moduleIds": [MODULE],
        }
        first, req1 = self._call("create_project_item", args, relay_side_effect=fake_relay)
        self.assertTrue(first["accepted"])
        self.assertFalse(first["replayed"])
        post_calls = [c for c in req1.call_args_list if c.args[0] == "/events"]
        self.assertEqual(len(post_calls), 1)
        sent = json.loads(post_calls[0].kwargs["payload"]["content"])
        self.assertEqual(sent["state"], STATE_BACKLOG)
        self.assertEqual(sent["modules"], [MODULE])

        # Replay rechecks live team ACL via /query and does not re-POST /events.
        second, req2 = self._call("create_project_item", args, relay_side_effect=fake_relay)
        self.assertTrue(second["replayed"])
        self.assertEqual([c for c in req2.call_args_list if c.args[0] == "/events"], [])
        self.assertGreaterEqual(len([c for c in req2.call_args_list if c.args[0] == "/query"]), 1)

        with self.assertRaises(ValidationError):
            self._call("create_project_item", {**args, "title": "Different title"}, relay_side_effect=fake_relay)

    def test_update_link_and_comment_project_item(self):
        def fake_relay(path, **kwargs):
            if path == "/query":
                return [item_state_event()] if kwargs["payload"][0]["kinds"] == [39102] else [team_state_event()]
            return {"event_id": kwargs["payload"]["id"], "accepted": True, "message": "updated"}

        upd, req_u = self._call(
            "update_project_item",
            {"teamId": TEAM, "requestId": REQUEST, "itemId": ITEM, "baseVersion": 2, "title": "Renamed"},
            relay_side_effect=fake_relay,
        )
        self.assertTrue(upd["accepted"])
        ev_u = [c for c in req_u.call_args_list if c.args[0] == "/events"][0].kwargs["payload"]
        self.assertEqual(ev_u["kind"], 44003)
        self.assertIn(["item", ITEM], ev_u["tags"])
        self.assertIn(["base", "2"], ev_u["tags"])

        lnk, req_l = self._call(
            "link_project_item",
            {
                "teamId": TEAM,
                "requestId": "9591b71a-afbc-47f2-97c2-bcab1c005ee5",
                "itemId": ITEM,
                "addLinks": [{"url": "https://github.com/MLAI-AUS-Inc/mlai-chat/pull/1056", "title": "PR #1056"}],
            },
            relay_side_effect=fake_relay,
        )
        self.assertTrue(lnk["accepted"])
        ev_l = [c for c in req_l.call_args_list if c.args[0] == "/events"][0].kwargs["payload"]
        self.assertEqual(ev_l["kind"], 44004)

        cmt, req_c = self._call(
            "comment_project_item",
            {"teamId": TEAM, "requestId": "a591b71a-afbc-47f2-97c2-bcab1c005ee5", "itemId": ITEM, "body": "Shipped!"},
            relay_side_effect=fake_relay,
        )
        self.assertTrue(cmt["accepted"])
        ev_c = [c for c in req_c.call_args_list if c.args[0] == "/events"][0].kwargs["payload"]
        self.assertEqual(ev_c["kind"], 9)
        self.assertIn(["e", ROOT_EVENT_ID, "", "root"], ev_c["tags"])
        self.assertIn(["a", f"39102:{RELAY_PUBKEY}:{ITEM}"], ev_c["tags"])
        self.assertIn("_Sent with Claude via MLAI MCP for", ev_c["content"])

    def test_manage_modules_labels_and_project_set_wire_format(self):
        def fake_relay(path, **kwargs):
            if path == "/query":
                return [team_state_event()]
            return {"event_id": kwargs["payload"]["id"], "accepted": True, "message": "updated"}

        mod_args = {
            "teamId": TEAM,
            "requestId": REQUEST,
            "operations": [
                {"action": "add", "name": "Projects MCP", "color": "#10b981", "projectId": PROJECT},
                {"action": "update", "id": MODULE, "name": "Core Platform"},
            ],
        }
        res, req = self._call("manage_project_modules", mod_args, relay_side_effect=fake_relay)
        self.assertEqual(len(res["modules"]), 2)
        self.assertEqual(len(res["addedIds"]), 1)
        self.assertEqual(res["updatedIds"], [MODULE])
        post_call = [c for c in req.call_args_list if c.args[0] == "/events"][0]
        self.assertEqual(post_call.kwargs["scope"], "projects:admin")
        self.assertEqual(post_call.kwargs["payload"]["kind"], 44001)
        self.assertIn(["base", "4"], post_call.kwargs["payload"]["tags"])

        # Deterministic retry produces identical generated UUID and replays cleanly.
        replay_res, _ = self._call("manage_project_modules", mod_args, relay_side_effect=fake_relay)
        self.assertTrue(replay_res["replayed"])
        self.assertEqual(replay_res["addedIds"], res["addedIds"])

        # Kind 44005 update includes "id" in content and only ["base", ...] in tags (no ["project", ...] tag).
        proj_res, proj_req = self._call(
            "create_or_update_project",
            {"teamId": TEAM, "requestId": "b591b71a-afbc-47f2-97c2-bcab1c005ee5", "projectId": PROJECT, "baseVersion": 3, "status": "started"},
            relay_side_effect=fake_relay,
        )
        self.assertTrue(proj_res["accepted"])
        ev_p = [c for c in proj_req.call_args_list if c.args[0] == "/events"][0].kwargs["payload"]
        self.assertEqual(ev_p["kind"], 44005)
        self.assertEqual(json.loads(ev_p["content"])["id"], PROJECT)
        self.assertIn(["base", "3"], ev_p["tags"])
        self.assertFalse(any(t[0] == "project" for t in ev_p["tags"]))

    def test_admin_disable_hides_tools_and_blocks_calls(self):
        admin_user = Obj(pk=1, email="admin@mlai.au", first_name="Sam", last_name="Admin")
        with patch.object(admin_projects_mcp, "mlai_admin_role", return_value="admin"):
            status = admin_projects_mcp.set_enabled(admin_user, False)
        self.assertFalse(status["enabled"])
        self.assertFalse(status["adminOverride"])
        names = {t["name"] for t in registry.catalogue(self.principal)}
        self.assertFalse(names & projects.NAMES)
        with self.assertRaises(ValidationError):
            self._call("list_project_teams", {}, relay_return=[])


@override_settings(**SETTINGS)
class ProjectsMcpOAuthAndAdminViewTests(SimpleTestCase):
    def setUp(self):
        cache.clear()
        self.client = oauth.register_client({"redirect_uris": ["https://example.test/callback"]})
        self.query = {
            "client_id": self.client["client_id"],
            "redirect_uri": self.client["redirect_uris"][0],
            "response_type": "code",
            "resource": config.mlai_url(),
            "code_challenge": "x" * 43,
            "code_challenge_method": "S256",
            "state": "projects-state",
        }

    def test_oauth_approve_enforces_projects_read_prerequisite_and_indexes_grant(self):
        intent = oauth.create_intent(self.query)
        user = Obj(pk=7, auth_version=1)
        session = Obj(pk="sess-1", user_id=7)
        with (
            patch.object(oauth, "_valid_session", return_value=True),
            patch.object(oauth, "assert_device_owner"),
            patch.object(projects, "validate_team_selection", return_value=[team_resource(role="admin")]),
        ):
            with self.assertRaises(ValidationError):
                oauth.approve_intent(
                    intent["requestId"],
                    user=user,
                    session=session,
                    company_id=None,
                    approve=True,
                    scopes=["projects:write"],
                    project_team_ids=[TEAM],
                )
            url = oauth.approve_intent(
                intent["requestId"],
                user=user,
                session=session,
                company_id=None,
                approve=True,
                scopes=["projects:read", "projects:write", "projects:admin"],
                project_team_ids=[TEAM],
            )
        self.assertIn("code=", url)
        indexed = cache.get(PROJECTS_ADMIN_GRANTS_CACHE_KEY) or []
        self.assertEqual(len(indexed), 1)

    def test_consent_view_exposes_project_teams_and_propagates_auth_failures(self):
        intent = oauth.create_intent(self.query)
        request = Obj(user=Obj(pk=7), auth=Obj(pk="session", user_id=7))
        with (
            patch.object(VibeRaisingCompany.objects, "filter") as companies,
            patch("community_chat.startups.agent_connections.companies_for_user") as scoped,
            patch("community_chat.startups.agent_connections.has_community_access", return_value=True),
            patch("startup_updates.mcp.community.consent_channels", return_value=[]),
        ):
            scoped.return_value.filter.return_value.order_by.return_value = []
            companies.return_value.order_by.return_value = []
            with patch.object(projects, "consent_teams", return_value=[team_resource(role="admin")]):
                res = AgentAuthorizationView().get(request, intent["requestId"])
            self.assertEqual(len(res.data["projectTeams"]), 1)
            self.assertEqual(res.data["projectTeams"][0]["id"], TEAM)

            with patch.object(projects, "consent_teams", side_effect=AuthenticationFailed("Session expired.")):
                with self.assertRaises(AuthenticationFailed):
                    AgentAuthorizationView().get(request, intent["requestId"])

    def test_non_admin_is_rejected(self):
        non_admin = Obj(pk=9, email="member@mlai.au")
        with patch.object(admin_projects_mcp, "mlai_admin_role", return_value="committee"):
            with self.assertRaises(AdminError):
                admin_projects_mcp.get_status(non_admin)
            with self.assertRaises(AdminError):
                admin_projects_mcp.set_enabled(non_admin, True)

    @patch.object(CommunityChatScopedThrottle, "allow_request", return_value=True)
    def test_admin_views_toggle_list_and_revoke_projects_grant(self, _throttle):
        admin_user = Obj(pk=1, email="admin@mlai.au", first_name="Callum", last_name="Holt", is_active=True, is_authenticated=True)
        p = make_principal()
        grant_id = p.grant["id"]
        cache.set(oauth.key("grant", grant_id), p.grant, timeout=3600)
        cache.set(PROJECTS_ADMIN_GRANTS_CACHE_KEY, [grant_id], timeout=3600)
        fake_users = MagicMock()
        fake_users.filter.return_value.only.return_value = [p.user]

        factory = APIRequestFactory()
        with (
            patch("community_chat.admin_views.is_mlai_admin_request", return_value=True),
            patch.object(admin_projects_mcp, "mlai_admin_role", return_value="admin"),
            patch.object(oauth, "valid_grant", return_value=p),
            patch.object(admin_projects_mcp, "get_user_model", return_value=Obj(objects=fake_users)),
        ):
            req_get = factory.get("/api/v1/community-chat/admin/projects-mcp/")
            force_authenticate(req_get, user=admin_user)
            res_get = AdminProjectsMcpView.as_view()(req_get)
            self.assertEqual(res_get.status_code, 200)
            self.assertEqual(len(res_get.data["activeGrants"]), 1)

            req_patch = factory.patch("/api/v1/community-chat/admin/projects-mcp/", {"enabled": False}, format="json")
            force_authenticate(req_patch, user=admin_user)
            res_patch = AdminProjectsMcpView.as_view()(req_patch)
            self.assertEqual(res_patch.status_code, 200)
            self.assertFalse(res_patch.data["enabled"])

            req_del = factory.delete(f"/api/v1/community-chat/admin/projects-mcp/grants/{grant_id}/")
            force_authenticate(req_del, user=admin_user)
            res_del = AdminProjectsMcpGrantView.as_view()(req_del, grant_id=grant_id)
            self.assertEqual(res_del.status_code, 200)
            self.assertEqual(res_del.data["activeGrants"], [])
            self.assertTrue(cache.get(oauth.key("revoked", grant_id)))
