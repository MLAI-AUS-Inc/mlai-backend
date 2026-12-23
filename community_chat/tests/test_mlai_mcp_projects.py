"""Database-free tests for MLAI Projects MCP tools, admin toggle, and revocation."""
import hashlib
import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import MagicMock, patch

from coincurve import PrivateKey, PublicKeyXOnly
from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import PermissionDenied, ValidationError

from community_chat import admin_projects_mcp, mcp_relay as relay
from community_chat.admin_access import AdminError
from startup_updates.mcp import oauth, projects, registry
from startup_updates.mcp.config import PROJECTS_ADMIN_GRANTS_CACHE_KEY, PROJECTS_SCOPES

TEAM = "04d89807-5884-4b0e-83cc-311abf13b648"
COMMUNITY = "7e399ce7-8d85-4970-ad8e-aa13bc3b028c"
PROJECT = "6c62328e-165c-48e9-9d97-f0615d6567cb"
MODULE = "04bb3f6c-5158-4444-9c4e-fa0192c8f734"
STATE_BACKLOG = "04935a35-7037-4107-af13-cc2a4745eea6"
ITEM = "44fbd65b-1b02-44c3-a8af-69e037e0ad8f"
REQUEST = "8591b71a-afbc-47f2-97c2-bcab1c005ee5"
OWNER = PrivateKey(bytes.fromhex("02" * 32)).public_key.format(compressed=True)[1:].hex()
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
        "pubkey": OWNER,
        "kind": 39100,
        "created_at": 1700000000,
        "tags": [["h", TEAM], ["d", "team"]],
        "content": json.dumps(
            {
                "identifier": "TECH",
                "version": 4,
                "states": [{"id": STATE_BACKLOG, "name": "Backlog", "type": "backlog", "position": 0}],
                "modules": [{"id": MODULE, "name": "Core", "color": "#2563eb", "project": PROJECT, "archived": False}],
                "labels": [],
            }
        ),
    }


def item_state_event():
    return {
        "id": "2" * 64,
        "pubkey": OWNER,
        "kind": 39102,
        "created_at": 1700000010,
        "tags": [["h", TEAM], ["d", f"item:{ITEM}"]],
        "content": json.dumps(
            {
                "id": ITEM,
                "key": "TECH-1",
                "version": 2,
                "title": "Add Projects MCP",
                "project": PROJECT,
                "state": STATE_BACKLOG,
                "modules": [MODULE],
                "labels": [],
                "create_event_id": "c" * 64,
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

    def test_list_project_items_filters_by_project_and_module(self):
        other_item = item_state_event()
        other_item["id"] = "3" * 64
        other_item["tags"] = [["h", TEAM], ["d", "item:99999999-1111-4111-8111-111111111111"]]
        other_item["content"] = json.dumps({"id": "99999999-1111-4111-8111-111111111111", "title": "Other", "project": PROJECT, "modules": []})
        res, _ = self._call(
            "list_project_items",
            {"teamId": TEAM, "projectId": PROJECT, "moduleId": MODULE},
            relay_return=[item_state_event(), other_item],
        )
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["id"], ITEM)

    def test_create_project_item_replays_idempotently_and_rejects_mismatch(self):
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

        second, req2 = self._call("create_project_item", args, relay_side_effect=fake_relay)
        self.assertTrue(second["replayed"])
        self.assertEqual([c for c in req2.call_args_list if c.args[0] == "/events"], [])

        with self.assertRaises(ValidationError):
            self._call("create_project_item", {**args, "title": "Different title"}, relay_side_effect=fake_relay)

    def test_manage_project_modules_appends_and_preserves_existing_ids(self):
        def fake_relay(path, **kwargs):
            if path == "/query":
                return [team_state_event()]
            return {"event_id": kwargs["payload"]["id"], "accepted": True, "message": "updated"}

        res, req = self._call(
            "manage_project_modules",
            {
                "teamId": TEAM,
                "requestId": REQUEST,
                "operations": [
                    {"action": "add", "name": "Projects MCP", "color": "#10b981", "projectId": PROJECT},
                    {"action": "update", "id": MODULE, "name": "Core Platform"},
                ],
            },
            relay_side_effect=fake_relay,
        )
        self.assertEqual(len(res["modules"]), 2)
        self.assertEqual(len(res["addedIds"]), 1)
        self.assertEqual(res["updatedIds"], [MODULE])
        post_call = [c for c in req.call_args_list if c.args[0] == "/events"][0]
        self.assertEqual(post_call.kwargs["scope"], "projects:admin")
        self.assertEqual(post_call.kwargs["payload"]["kind"], 44001)
        self.assertIn(["base", "4"], post_call.kwargs["payload"]["tags"])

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
class ProjectsMcpAdminTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def test_non_admin_is_rejected(self):
        non_admin = Obj(pk=9, email="member@mlai.au")
        with patch.object(admin_projects_mcp, "mlai_admin_role", return_value="committee"):
            with self.assertRaises(AdminError):
                admin_projects_mcp.get_status(non_admin)
            with self.assertRaises(AdminError):
                admin_projects_mcp.set_enabled(non_admin, True)

    def test_admin_can_list_and_revoke_projects_grant(self):
        admin_user = Obj(pk=1, email="admin@mlai.au", first_name="Callum", last_name="Holt")
        p = make_principal()
        grant_id = p.grant["id"]
        cache.set(oauth.key("grant", grant_id), p.grant, timeout=3600)
        cache.set(PROJECTS_ADMIN_GRANTS_CACHE_KEY, [grant_id], timeout=3600)

        fake_users = MagicMock()
        fake_users.filter.return_value.only.return_value = [p.user]
        with (
            patch.object(admin_projects_mcp, "mlai_admin_role", return_value="admin"),
            patch.object(oauth, "valid_grant", return_value=p),
            patch.object(admin_projects_mcp, "get_user_model", return_value=Obj(objects=fake_users)),
        ):
            status = admin_projects_mcp.get_status(admin_user)
            self.assertEqual(len(status["activeGrants"]), 1)
            self.assertEqual(status["activeGrants"][0]["id"], grant_id)

            after = admin_projects_mcp.revoke_grant(admin_user, grant_id)
            self.assertEqual(after["activeGrants"], [])
            self.assertTrue(cache.get(oauth.key("revoked", grant_id)))
