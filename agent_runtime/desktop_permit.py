"""Read-only dispatch authorization for an operator-paired desktop Dot."""
import json
import secrets
from pathlib import Path

from django.conf import settings
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from . import dot_link, dot_matrix
from .authentication import bearer_value, token_hash
from .dot_link_views import installation
from .views import RuntimeView


class DesktopPermitView(RuntimeView):
    authentication_classes = ()
    permission_classes = ()

    def get(self, request, installation_id):
        digest = token_hash(bearer_value(request))
        deny = PermissionDenied("Desktop connection unavailable.")
        bindings = settings.AGENT_RUNTIME_DOT_MATRIX_BINDINGS_FILE
        if not bindings:
            raise deny
        try:
            with Path(bindings).with_name("desktop-permits.json").open("rb") as stream:
                pair = json.loads(stream.read(65537))[str(installation_id)]
            if not secrets.compare_digest(pair["key_sha256"], digest):
                raise deny
            row = installation(installation_id)
            grant, context = dot_link.current(row)
            binding = dot_matrix.configured_binding(row)
            if (not binding or not grant or context != pair["context"]
                    or binding.fingerprint() != pair["binding"]):
                raise deny
        except (OSError, ValueError, KeyError, TypeError):
            raise deny from None
        return Response(status=204, headers={"Cache-Control": "no-store"})
