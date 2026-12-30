"""How a letter leaves: the signed Chat message and the email, with only the providers replaced."""
import base64
import hashlib
import json
from unittest.mock import patch
from uuid import uuid4
from django.test import SimpleTestCase,override_settings
from agent_runtime import native_crypto
from agent_runtime.webhook_transport import WebhookResponse,CallbackEndpointError
from . import website_notification_transport as transport

KEY="01"*32 # Synthetic local signing fixture, never a deployed key.
RECIPIENT=native_crypto.public_key(native_crypto.signing_key("02"*32))


@override_settings(ARTICLES_GOAL_NOTIFIER_PRIVATE_KEY=KEY,COMMUNITY_CHAT_RELAY_URL="wss://chat.mlai.au",RESEND_API_KEY="synthetic",RESEND_FROM_EMAIL="MLAI <notifications@example.test>")
class TransportTests(SimpleTestCase):
    def test_actual_signed_event_http_auth_and_replay_keep_same_message_id(self):
        event=native_crypto.sign_event(native_crypto.signing_key(KEY),kind=9,created_at=1234567,
            tags=[["h",str(uuid4())],["p",RECIPIENT]],content="Your draft is ready")
        captured=[]
        def send(url,body,headers,**options):
            captured.append((url,body,headers,options))
            return WebhookResponse(200,json.dumps({"accepted":True,"event_id":json.loads(body)["id"],"message":"stored"}).encode())
        with patch.object(transport,"post_webhook",side_effect=send):
            transport.post_event(event);transport.post_event(event)
        self.assertEqual(captured[0][1],captured[1][1])
        for url,body,headers,options in captured:
            auth=json.loads(base64.b64decode(headers["Authorization"].split(" ",1)[1]))
            self.assertEqual(url,"https://chat.mlai.au/events")
            self.assertIn(["payload",hashlib.sha256(body).hexdigest()],auth["tags"])
            self.assertIn(["u",url],auth["tags"])
            self.assertEqual(auth["kind"],27235)
            from coincurve import PublicKeyXOnly
            self.assertTrue(PublicKeyXOnly(bytes.fromhex(auth["pubkey"])).verify(bytes.fromhex(auth["sig"]),bytes.fromhex(auth["id"])))
            self.assertTrue(options["max_response_bytes"]<=16384)
        self.assertNotEqual(captured[0][2]["Authorization"],captured[1][2]["Authorization"])

    def test_dm_open_reissues_command_after_lost_response_and_reuses_returned_channel(self):
        channel=str(uuid4());events=[]
        def send(url,body,headers,**kwargs):
            event=json.loads(body);events.append(event)
            if len(events)==1:raise CallbackEndpointError("timeout")
            return WebhookResponse(200,json.dumps({"event_id":event["id"],"accepted":True,"message":"response:"+json.dumps({"channel_id":channel,"created":False})}).encode())
        with patch.object(transport,"post_webhook",side_effect=send):
            with self.assertRaises(transport.NotificationTransportError):transport.open_dm([RECIPIENT],"notice")
            self.assertEqual(transport.open_dm([RECIPIENT],"notice"),channel)
        self.assertNotEqual(events[0]["id"],events[1]["id"])
        self.assertTrue(all(["p",RECIPIENT] in event["tags"] for event in events))

    def test_wrong_event_signer_or_provider_acceptance_is_never_success(self):
        event=native_crypto.sign_event(native_crypto.signing_key("02"*32),kind=9,created_at=1,tags=[],content="")
        with patch.object(transport,"post_webhook") as send,self.assertRaises(transport.NotificationTransportError):transport.post_event(event)
        send.assert_not_called()
        event=native_crypto.sign_event(native_crypto.signing_key(KEY),kind=9,created_at=1,tags=[],content="")
        for status,value in ((200,{"accepted":True,"event_id":"wrong"}),(403,{"message":"token=credential-canary"}),(503,{})):
            with patch.object(transport,"post_webhook",return_value=WebhookResponse(status,json.dumps(value).encode())):
                with self.assertRaises(transport.NotificationTransportError) as error:transport.post_event(event)
                self.assertNotIn("canary",str(error.exception))

    def test_frozen_resend_request_uses_same_idempotency_key_and_only_safe_ack(self):
        payload={"from":"MLAI <notifications@example.test>","to":["owner@example.test"],"subject":"Your draft is ready","text":"Read it"}
        identifier=str(uuid4())
        with patch.object(transport,"post_webhook",return_value=WebhookResponse(200,json.dumps({"id":identifier}).encode())) as send:
            self.assertEqual(transport.post_email(payload,"founder-transition:one"),identifier)
            with override_settings(RESEND_FROM_EMAIL="Changed <changed@example.test>"):transport.post_email(payload,"founder-transition:one")
        self.assertEqual(send.call_args_list[0].args[1],send.call_args_list[1].args[1])
        self.assertEqual(send.call_args.kwargs["timeout"],10)
        self.assertEqual(send.call_args.args[2]["Idempotency-Key"],"founder-transition:one")
        for value in ({"id":"token=credential-canary"},{"name":"concurrent_idempotent_requests"}):
            with patch.object(transport,"post_webhook",return_value=WebhookResponse(200 if "id" in value else 409,json.dumps(value).encode())):
                with self.assertRaises(transport.NotificationTransportError):transport.post_email(payload,"founder-transition:one")
