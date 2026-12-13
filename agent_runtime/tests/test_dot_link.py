"""Database-free contracts for native Dot setup and its provider trust boundary."""

import hashlib
import json
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone as utc_timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from agent_runtime import dot_link as link, dot_link_views as views, dot_matrix as matrix
from agent_runtime.policy import AgentPermissionDenied


INSTALLATION = UUID("6ebed9bf-c783-4ce7-ac92-85b31551e9f1")
COMMUNITY = "1e6b2398-b7d4-4f67-8766-5ee494ba0eec"
CHANNEL = "9ff24666-30c0-4b13-a245-e0abe72d35ef"
KEY = "e" * 64
BOUND = matrix.Binding("https://matrix.invalid", CHANNEL, "!one:matrix.invalid", "@owner:matrix.invalid",
    "@maek:matrix.invalid", 123, "synthetic-matrix-access")
S = "v" * 43
PAIR = "c" * 64


@override_settings(AGENT_RUNTIME_ENABLED=True, AGENT_RUNTIME_NATIVE_ENABLED=True,
    AGENT_RUNTIME_DOT_LINK_INSTALLATIONS={str(INSTALLATION)},
    AGENT_RUNTIME_DOT_LINK_BROKER_URL="https://broker.invalid/link",
    AGENT_RUNTIME_DOT_LINK_SERVICE_KEY="s" * 40, AGENT_RUNTIME_ISSUER="https://api.mlai.invalid",
    AGENT_RUNTIME_NATIVE_COMMUNITIES={COMMUNITY: {"relay_url": "https://relay.invalid", "channel_ids": [CHANNEL]}})
class DotLinkTests(SimpleTestCase):
    def setUp(self):
        self.enterContext(patch("agent_runtime.bridge_signin.has_link_history", return_value=False))
        directory = self.enterContext(TemporaryDirectory())
        file = Path(directory) / "bindings.json"
        file.write_text("{}")
        self.enterContext(override_settings(AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE=str(file),
            AGENT_RUNTIME_DOT_MATRIX_ORIGIN=BOUND.origin))
        self.owner = SimpleNamespace(pk=7, is_active=True, is_authenticated=True)
        self.device = SimpleNamespace(pk=2, public_key=KEY)
        self.row = SimpleNamespace(pk=INSTALLATION, app_id="openai-dot", is_active=True, state="active",
            public_key="a" * 64, owner=self.owner, owner_id=7, owner_device=self.device,
            owner_device_id=2, owner_attestation=["signed"], community_id=UUID(COMMUNITY), organization_id=None)
        self.grant = SimpleNamespace(pk=uuid4(), generation=2, installation_id=INSTALLATION,
            installation=self.row, expires_at=timezone.now() + timedelta(days=2), revoked_at=None,
            scopes=["events:read", "messages:read", "messages:reply"],
            resources=[f"community:{COMMUNITY}:channel:{CHANNEL}"])
        self.device_lookup = self.enterContext(patch.object(link.native_sources, "current_device", return_value=self.device))
        self.enterContext(patch.object(link.native_installations, "latest_grant", return_value=self.grant))
        self.context = link.authority(self.row, self.grant)
        self.readiness = {"method": link.AUTH_METHOD, "ready": True, "pairing": PAIR}

    def test_only_live_broker_capability_is_shown_for_exact_enrollment(self):
        self.assertEqual(link.link_fields(self.row, self.grant, now=timezone.now()), {"native_link_available": False})
        self.assertEqual(link.publish_readiness(self.row, self.readiness), {"expires_in": 90})
        self.assertTrue(link.ready_pairing(self.context))
        self.grant.generation += 1
        self.assertFalse(link.link_fields(self.row, self.grant, now=timezone.now())["native_link_available"])
        self.grant.generation -= 1
        self.assertEqual(link.publish_readiness(self.row, {**self.readiness, "ready": False}), {"expires_in": 0})
        self.assertFalse(link.ready_pairing(self.context))
        with self.assertRaises(ValidationError):
            link.publish_readiness(self.row, {**self.readiness, "method": "identity-only"})
        self.row.pk = uuid4()
        self.assertEqual(link.link_fields(self.row, self.grant, now=timezone.now()), {})
        with self.assertRaises(NotFound):
            link.publish_readiness(self.row, self.readiness)

    def test_invalid_configuration_or_data_cannot_advertise_login(self):
        for bad in ("http://broker.invalid", "https://name@broker.invalid/", "https://broker.invalid/?x=1",
                    "https://broker.invalid/#fragment", "https://a\\b.invalid", "https://broker.invalid:99999/"):
            with self.subTest(bad=bad), override_settings(AGENT_RUNTIME_DOT_LINK_BROKER_URL=bad):
                self.assertFalse(link.configured())
                self.assertFalse(link.ready_pairing(self.context))
        with override_settings(AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE="/missing/volumes/bindings"):
            self.assertFalse(link.configured())
        with patch.object(link.cache, "get", side_effect=ConnectionError):
            self.assertFalse(link.ready_pairing(self.context))

    def test_inactive_expired_wrong_device_wrong_tenant_deny(self):
        self.row.state = "paused"
        self.assertEqual(link.link_fields(self.row, self.grant, now=timezone.now()), {"native_link_available": False})
        self.assertEqual(link.link_fields(self.row, None, now=timezone.now()), {"native_link_available": False})
        with self.assertRaises(AgentPermissionDenied):
            link.require_ready(self.row)
        self.row.state = "active"
        self.grant.expires_at = timezone.now() - timedelta(seconds=1)
        with self.assertRaises(AgentPermissionDenied):
            link.require_ready(self.row)
        self.grant.expires_at = timezone.now() + timedelta(days=1)
        self.row.owner_device_id = 999
        with self.assertRaises(PermissionDenied):
            link.require_ready(self.row)
        self.row.owner_device_id = 2
        self.grant.resources = [f"community:{uuid4()}:channel:{CHANNEL}"]
        with self.assertRaises(PermissionDenied):
            link.require_ready(self.row)

    def test_start_issues_one_opaque_url_and_keeps_secret_out_of_audit(self):
        self.assertRaises(matrix.BridgeUnavailable, link.start, self.row)
        link.publish_readiness(self.row, self.readiness)
        with patch.object(matrix, "configured_binding", return_value=None), patch.object(link, "completion_id",
                return_value=None), patch.object(link.transaction, "atomic", return_value=nullcontext()), patch.object(
                link.runtime, "_grant", return_value=self.grant), patch.object(link.runtime, "audit") as audit:
            result = link.start(self.row)
        self.assertEqual(result["expires_in"], 900)
        parsed = urlsplit(result["url"])
        self.assertEqual(parsed.netloc, "api.mlai.invalid")
        self.assertEqual(resolve(parsed.path).url_name, "native-dot-link-authorize")
        query = parse_qs(parsed.query)
        self.assertEqual(set(query), {"state"})
        state, = query["state"]
        self.assertRegex(state, r"^[A-Za-z0-9_-]{43}$")
        self.assertNotIn(state, str(audit.call_args))
        self.assertEqual(audit.call_args.kwargs["nonce"], hashlib.sha256(state.encode()).hexdigest())
        self.assertEqual(audit.call_args.kwargs["context"], self.context)

    def test_redirect_requires_latest_unexpired_unused_owner_grant(self):
        link.publish_readiness(self.row, self.readiness)
        now = timezone.now()
        issue = SimpleNamespace(pk=8, created_at=now, metadata={"nonce": link.digest(S), "context": self.context,
            "pairing": PAIR, "broker": link.canonical_hash("https://broker.invalid/link")})
        with patch.object(link.AgentAuditEvent, "objects") as rows:
            rows.filter.return_value.order_by.return_value.first.return_value = issue
            rows.filter.return_value.exists.return_value = False
            self.assertEqual(parse_qs(urlsplit(link.redirect_url(self.row, S)).query),
                             {"installation_id": [str(self.row.pk)], "state": [S]})
            for state in ("w" * 43, "", S + "x"):
                self.assertRaises(PermissionDenied, link.redirect_url, self.row, state)
            rows.filter.return_value.exists.return_value = True
            self.assertRaises(PermissionDenied, link.redirect_url, self.row, S)
            issue.created_at -= timedelta(seconds=901)
            self.assertRaises(PermissionDenied, link.pending, self.grant, self.context, S, now=now)

    def test_issued_link_cannot_claim_a_different_room_or_use_other_nonce(self):
        data = {"state": S, "binding": BOUND.fingerprint(), "pairing": PAIR}
        for candidate, nonce, fingerprint in ((None, None, data["binding"]), (BOUND, "0"*64, data["binding"]),
                                              (BOUND, link.digest(S), "f"*64)):
            with patch.object(link, "pending", return_value=SimpleNamespace(metadata={
                    "pairing": PAIR, "broker": link.canonical_hash("https://broker.invalid/link")})), patch.object(matrix, "provisioned_binding",
                    return_value=(candidate, nonce)), patch.object(matrix.Binding, "verify_room") as verify:
                self.assertRaises(PermissionDenied, link.complete, self.row, {**data, "binding": fingerprint})
                verify.assert_not_called()

    def test_other_provider_account_cannot_complete_or_silently_replace_redirect(self):
        link.publish_readiness(self.row, self.readiness)
        issued = SimpleNamespace(pk=2, metadata={"pairing": PAIR, "broker": link.canonical_hash("https://broker.invalid/link")})
        with patch.object(link, "pending", return_value=issued), patch.object(matrix, "provisioned_binding") as staged:
            with self.assertRaises(PermissionDenied):
                link.complete(self.row, {"state": S, "pairing": "9" * 64, "binding": BOUND.fingerprint()})
            staged.assert_not_called()
            link.publish_readiness(self.row, {**self.readiness, "pairing": "9" * 64})
            self.assertRaises(PermissionDenied, link.redirect_url, self.row, S)

    def test_finish_verifies_private_room_then_rechecks_authority_and_persists_receipt_once(self):
        data = {"state": S, "binding": BOUND.fingerprint(), "pairing": PAIR}
        issued = SimpleNamespace(pk=6, metadata={"pairing": PAIR, "broker": link.canonical_hash("https://broker.invalid/link")})
        order = []
        with patch.object(link, "pending", return_value=issued) as check, patch.object(
                matrix, "provisioned_binding", return_value=(BOUND, link.digest(S))), patch.object(
                matrix.Binding, "verify_room", side_effect=lambda: order.append("matrix")), patch.object(
                link.transaction, "atomic", return_value=nullcontext()), patch.object(link.runtime,
                "_grant", side_effect=lambda pk: order.append("lock") or self.grant), patch.object(
                link.AgentAuditEvent, "objects") as rows, patch.object(link.runtime, "audit") as audit:
            rows.filter.return_value.first.return_value = None
            self.assertEqual(link.complete(self.row, data), {"linked": True})
            self.assertEqual(order, ["matrix", "lock"])
            self.assertEqual(check.call_count, 2)
            self.assertEqual(audit.call_args.kwargs, {"grant": self.grant, "request": issued.pk,
                "context": self.context, "nonce": link.digest(S), "binding": BOUND.fingerprint()})
            rows.filter.return_value.first.return_value = SimpleNamespace(metadata={"binding": BOUND.fingerprint()})
            self.assertEqual(link.complete(self.row, data), {"linked": True})
            audit.assert_called_once()
            rows.filter.return_value.first.return_value.metadata["binding"] = "changed"
            self.assertRaises(PermissionDenied, link.complete, self.row, data)

    def test_broker_file_alone_or_duplicate_room_cannot_activate_a_link(self):
        entry = {"owner_id": 7, "room": BOUND.room, "channel": CHANNEL, "human": BOUND.human, "dot": BOUND.dot,
                 "since_ms": BOUND.since_ms, "token": "synthetic-matrix-access"}
        with TemporaryDirectory() as directory:
            file = Path(directory) / "bindings.json"
            with override_settings(AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE=str(file),
                    AGENT_RUNTIME_DOT_MATRIX_ORIGIN=BOUND.origin), patch.object(link.AgentAuditEvent, "objects") as rows:
                file.write_text(json.dumps({str(INSTALLATION): entry}))
                self.assertIsNone(matrix.configured_binding(self.row))
                staged = {**entry, "link_state_sha256": link.digest(S)}
                file.write_text(json.dumps({str(INSTALLATION): staged}))
                latest = rows.filter.return_value.order_by.return_value.first
                latest.return_value = None
                self.assertIsNone(matrix.configured_binding(self.row))
                # The broker's old cursor must never reveal pre-link messages or approvals.
                latest.return_value = SimpleNamespace(event_type=link.LINKED,
                    created_at=datetime.fromtimestamp(2, tz=utc_timezone.utc).replace(microsecond=1),
                    metadata={"nonce": link.digest(S), "binding": BOUND.fingerprint()})
                binding = matrix.configured_binding(self.row)
                self.assertEqual(binding.since_ms, 2001)
                self.assertEqual(matrix.configured_binding(self.row), binding)
                for kind in ("m.room.message", matrix.POLL_START):
                    event = {"sender": binding.dot, "event_id": "$sample", "type": kind, "content": {}}
                    self.assertFalse(binding.accepts({**event, "origin_server_ts": 2000}))
                    self.assertTrue(binding.accepts({**event, "origin_server_ts": 2001}))
                file.write_text(json.dumps({str(INSTALLATION): {**staged, "since_ms": 2500}}))
                later, _ = matrix.provisioned_binding(self.row)
                latest.return_value.metadata["binding"] = later.fingerprint()
                self.assertEqual(matrix.configured_binding(self.row).since_ms, 2500)
                file.write_text(json.dumps({str(INSTALLATION): staged}))
                latest.return_value.metadata["binding"] = BOUND.fingerprint()
                self.assertEqual(rows.filter.call_args.kwargs, {"grant": self.grant, "event_type__in": (link.ISSUED, link.LINKED),
                    "metadata__context": self.context})
                latest.return_value.event_type = link.ISSUED
                self.assertIsNone(matrix.configured_binding(self.row))
                latest.return_value.event_type = link.LINKED
                latest.return_value.metadata["nonce"] = "1" * 64
                self.assertIsNone(matrix.configured_binding(self.row))
                file.write_text(json.dumps({str(INSTALLATION): staged, str(uuid4()): entry}))
                self.assertRaises(matrix.BridgeUnavailable, matrix.provisioned_binding, self.row)

    def test_real_routes_require_owner_device_consent_or_dedicated_broker_secret(self):
        root = f"/api/v1/agent-runtime/installations/{INSTALLATION}/link/"
        factory = APIRequestFactory()
        with patch.object(views, "installation", return_value=self.row) as scoped, patch.object(link, "start") as start:
            for data, key in (({"authorize_bridge": False}, KEY), ({"url": "https://invalid"}, KEY),
                              ({"authorize_bridge": True}, "x"), ({"authorize_bridge": True}, "b"*64)):
                request = factory.post(root, data, format="json", HTTP_X_MLAI_PUBLIC_KEY=key)
                force_authenticate(request, user=self.owner)
                response = resolve(root).func(request, installation_id=INSTALLATION)
                self.assertIn(response.status_code, (400, 403))
                self.assertEqual(response["Cache-Control"], "no-store")
                self.assertEqual(scoped.call_args.kwargs, {"owner": self.owner})
            start.assert_not_called()
        internal = f"/api/v1/agent-runtime/internal/dot-link/{INSTALLATION}/readiness/"
        with patch.object(views, "installation") as lookup:
            request = factory.post(internal, self.readiness, format="json", HTTP_AUTHORIZATION="Bearer wrong")
            response = resolve(internal).func(request, installation_id=INSTALLATION)
            self.assertEqual(response.status_code, 403)
            lookup.assert_not_called()
            lookup.return_value = self.row
            request = factory.post(internal, self.readiness, format="json", HTTP_AUTHORIZATION="Bearer " + "s"*40)
            self.assertEqual(resolve(internal).func(request, installation_id=INSTALLATION).status_code, 200)

    def test_redirect_and_owner_start_are_uncacheable_and_suppress_referrer(self):
        root = f"/api/v1/agent-runtime/installations/{INSTALLATION}/link/"
        factory = APIRequestFactory()
        with patch.object(views, "installation", return_value=self.row), patch.object(link, "start",
                return_value={"url": "https://api.mlai.invalid", "expires_in": 900}), patch.object(
                link, "redirect_url", return_value="https://broker.invalid/link"):
            post = factory.post(root, {"authorize_bridge": True}, format="json", HTTP_X_MLAI_PUBLIC_KEY=KEY)
            force_authenticate(post, user=self.owner)
            start = resolve(root).func(post, installation_id=INSTALLATION)
            self.assertEqual(start.status_code, 201)
            path = root + "authorize/"
            go = resolve(path).func(factory.get(path, {"state": S}), installation_id=INSTALLATION)
            self.assertEqual(go.status_code, 302)
            self.assertEqual(go["Location"], "https://broker.invalid/link")
            for response in (start, go):
                self.assertEqual(response["Cache-Control"], "no-store")
                self.assertEqual(response["Referrer-Policy"], "no-referrer")

    def test_signed_in_poll_verifies_room_and_does_not_return_tokens(self):
        root = f"/api/v1/agent-runtime/installations/{INSTALLATION}/link/"
        request = APIRequestFactory().get(root, HTTP_X_MLAI_PUBLIC_KEY=KEY)
        force_authenticate(request, user=self.owner)
        with patch.object(views, "installation", return_value=self.row), patch.object(matrix,
                "configured_binding", return_value=BOUND), patch.object(matrix.Binding, "verify_room") as verify:
            self.assertEqual(resolve(root).func(request, installation_id=INSTALLATION).data, {"linked": True})
            verify.assert_called_once_with()
            verify.side_effect = PermissionDenied("Room members changed.")
            self.assertEqual(resolve(root).func(request, installation_id=INSTALLATION).status_code, 403)
