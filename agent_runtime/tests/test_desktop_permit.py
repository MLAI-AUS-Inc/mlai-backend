import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.test import SimpleTestCase
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIRequestFactory

from agent_runtime.authentication import token_hash
from agent_runtime.desktop_permit import DesktopPermitView


class DesktopPermitTests(SimpleTestCase):
    def test_permit_requires_the_exact_live_grant_and_binding(self):
        pk = uuid4()
        factory = APIRequestFactory()
        view = DesktopPermitView.as_view()
        with tempfile.TemporaryDirectory() as directory, self.settings(AGENT_RUNTIME_ENABLED=True,
                AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE=str(Path(directory, "bindings.json"))):
            self.assertIn(view(factory.get("/"), installation_id=pk).status_code,(401,403))
            auth = {"HTTP_AUTHORIZATION":"Bearer " + "a" * 40}
            def get():
                return view(factory.get("/", **auth),installation_id=pk).status_code
            self.assertEqual(get(),403)
            Path(directory,"desktop-permits.json").write_text(json.dumps({str(pk):
                {"binding":"room1","context":"generation1","key_sha256":token_hash("a"*40)}}))
            with patch("agent_runtime.desktop_permit.installation"), \
                    patch("agent_runtime.desktop_permit.dot_link.current") as authority, \
                    patch("agent_runtime.desktop_permit.dot_matrix.configured_binding") as binding:
                authority.return_value = object(),"generation1"
                binding.return_value = SimpleNamespace(fingerprint=lambda:"room1")
                self.assertEqual(get(),204)
                authority.return_value = object(),"generation2"
                self.assertEqual(get(),403)
                authority.side_effect = PermissionDenied()
                self.assertEqual(get(),403)
                authority.side_effect = None
                authority.return_value = object(),"generation1"
                binding.return_value = None
                self.assertEqual(get(),403)
