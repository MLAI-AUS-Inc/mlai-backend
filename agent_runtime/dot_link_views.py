"""In-product owner linking and the separately authenticated Dot broker boundary."""

import base64
import hashlib

from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import MethodNotAllowed, PermissionDenied, ValidationError
from rest_framework.response import Response

from community_chat.authentication import CommunityChatAccountAuthentication

from . import bridge_selection, bridge_signin, dot_link, dot_matrix, grok_routine_link, native_sources, native_providers, private_inbox_link
from .authentication import require_service_key
from .models import AgentInstallation
from .native_views import NativeOwnerView, native_crypto_public_key
from .views import RuntimeView


def installation(installation_id, **scope):
    return get_object_or_404(AgentInstallation.objects.select_related("owner", "owner_device"), pk=installation_id,
        app_id__in=native_providers.PERSONAL_APP_IDS if "owner" in scope else ("openai-dot",),
        is_active=True, state="active", **scope)


def _private_link(row):
    if private_inbox_link.serves(row):
        return private_inbox_link
    if grok_routine_link.serves(row):
        return grok_routine_link
    return None


class OwnerDotLinkView(NativeOwnerView):
    def owner_installation(self, request, installation_id, *, cleanup=False):
        native_sources.require_native()
        row = installation(installation_id, owner=request.user)
        key = request.headers.get("X-MLAI-Public-Key", "")
        if not native_crypto_public_key(key):
            raise PermissionDenied("Use a verified MLAI Chat device.")
        native_sources.current_device(request.user, public_key=key)
        enabled = _private_link(row) is not None or bridge_signin.enabled_for(row)
        if enabled and not cleanup:
            dot_link.require_membership(row)
        if row.app_id != bridge_signin.DEFAULT_PROVIDER and not enabled:
            raise PermissionDenied(bridge_signin.NOT_AVAILABLE)
        return row

    def enrolling_device(self, request, row):
        if not row.owner_device_id or row.owner_device.public_key != request.headers["X-MLAI-Public-Key"]:
            raise PermissionDenied("Start sign-in with the device that enrolled this Dot.")

    def get(self, request, installation_id):
        row = self.owner_installation(request, installation_id)
        if link := _private_link(row):
            return Response(link.status(row, request.headers["X-MLAI-Public-Key"]))
        if bridge_signin.enabled_for(row):
            return Response(bridge_signin.status(row, request.headers["X-MLAI-Public-Key"]))
        dot_link.current(row)
        binding = dot_matrix.configured_binding(row)
        if binding is not None:
            binding.verify_room()
        return Response({"linked": binding is not None})

    def post(self, request, installation_id):
        row = self.owner_installation(request, installation_id)
        if not isinstance(request.data, dict) or set(request.data) != {"authorize_bridge"} or request.data["authorize_bridge"] is not True:
            raise ValidationError("Approve connecting this agent first.")
        if link := _private_link(row):
            return Response(link.start(row, request.headers["X-MLAI-Public-Key"]), status=201)
        if bridge_signin.enabled_for(row):
            # The bridge holds the session for the owner's account, so any of their verified devices may start it.
            return Response(bridge_signin.start(row, request.headers["X-MLAI-Public-Key"]), status=201)
        self.enrolling_device(request, row)
        return Response(dot_link.start(row), status=201)

    def delete(self, request, installation_id):
        """Disconnect the provider session and stop serving the room."""
        row = self.owner_installation(request, installation_id, cleanup=True)
        if link := _private_link(row):
            return Response(link.disconnect(row))
        if not bridge_signin.enabled_for(row):
            raise PermissionDenied(bridge_signin.NOT_AVAILABLE)
        return Response(bridge_signin.disconnect(row))


class OwnerDotLinkStepView(OwnerDotLinkView):
    """Forward one completed sign-in step. Its body holds provider credentials: never log it."""

    def get(self, request, installation_id):
        raise MethodNotAllowed("GET")

    def delete(self, request, installation_id):
        raise MethodNotAllowed("DELETE")

    def post(self, request, installation_id):
        row = self.owner_installation(request, installation_id)
        if link := _private_link(row):
            return Response(link.submit(row, request.data, request.headers["X-MLAI-Public-Key"]))
        if not bridge_signin.enabled_for(row):
            raise PermissionDenied(bridge_signin.NOT_AVAILABLE)
        # Only the device that started this sign-in can finish it.
        return Response(bridge_signin.submit(row, request.data, request.headers["X-MLAI-Public-Key"]))


class OwnerInboxKeyView(OwnerDotLinkStepView):
    """Issue an installation-scoped key directly to the verified owner once."""
    authentication_classes = (CommunityChatAccountAuthentication,)

    def post(self, request, installation_id):
        row = self.owner_installation(request, installation_id)
        from community_chat.models import CommunityChatAccountSession
        if (not private_inbox_link.serves(row) or not isinstance(request.auth, CommunityChatAccountSession)
                or request.auth.user_id != row.owner_id or not request.auth.public_key
                or request.auth.public_key != request.headers.get("X-MLAI-Public-Key")):
            raise PermissionDenied("Use a verified device signed in to MLAI Chat to pair your connector.")
        token = private_inbox_link.issue_key(row, request.data)
        return Response({"token": token}, status=201, headers={"Cache-Control": "no-store"})


class OwnerBridgeChoiceView(OwnerDotLinkStepView):
    """Bind an eligible provider conversation selected by the device that signed in."""

    def post(self, request, installation_id):
        row = self.owner_installation(request, installation_id)
        return Response(bridge_selection.choose(row, request.data, request.headers["X-MLAI-Public-Key"]))


class OwnerDotLinkCancelView(OwnerDotLinkStepView):
    """The owner closed the sign-in window before it finished."""

    def post(self, request, installation_id):
        row = self.owner_installation(request, installation_id, cleanup=True)
        if link := _private_link(row):
            return Response(link.cancel(row, request.headers["X-MLAI-Public-Key"]))
        if not bridge_signin.enabled_for(row):
            raise PermissionDenied(bridge_signin.NOT_AVAILABLE)
        return Response(bridge_signin.cancel(row, request.headers["X-MLAI-Public-Key"]))


class OwnerConnectedProfileView(OwnerDotLinkStepView):
    """The verified Dot identity and its owner-private display preferences."""

    def get(self, request, installation_id):
        from . import connected_profile
        return Response(connected_profile.read(self.owner_installation(request, installation_id)))

    def post(self, request, installation_id):
        from . import connected_profile
        row = self.owner_installation(request, installation_id)
        connected_profile.choose(row, request.data)
        return Response(status=204)


class OwnerDotPictureView(OwnerDotLinkStepView):
    """The Dot's own ChatGPT picture, for the owner's app to save as the Dot's avatar."""

    def get(self, request, installation_id):
        row = self.owner_installation(request, installation_id)
        # Previous clients automatically uploaded every successful response to
        # community media. Only an explicit publication may read this legacy
        # transfer endpoint for a connected Dot. Private avatars use link/profile/.
        picture = bridge_signin.dot_picture(row, publish_revision=request.query_params.get("publish", ""))
        if picture is None:
            return Response({"detail": "This Dot has no ChatGPT picture."}, status=404)
        data, kind = picture
        # sha256 lets the app tell whether it already saved this exact picture.
        return Response({"type": kind, "data": base64.b64encode(data).decode("ascii"),
                         "sha256": hashlib.sha256(data).hexdigest()})

    def post(self, request, installation_id):
        raise MethodNotAllowed("POST")


class DotAuthorizeView(RuntimeView):
    authentication_classes = ()
    permission_classes = ()

    def get(self, request, installation_id):
        if set(request.query_params) != {"state"} or len(request.query_params.getlist("state")) != 1:
            raise ValidationError("Invalid Dot sign-in.")
        # Reject malformed state before looking up a concrete account.
        state = request.query_params["state"]
        dot_link.digest(state)
        row = installation(installation_id)
        return HttpResponseRedirect(dot_link.redirect_url(row, state))


class DotBrokerView(RuntimeView):
    authentication_classes = ()
    permission_classes = ()
    operation = None

    def post(self, request, installation_id):
        require_service_key(request, setting="AGENT_RUNTIME_DOT_LINK_SERVICE_KEY")
        native_sources.require_native()
        if len(request.body) > 2048:
            raise ValidationError("Request is too large.")
        return Response(self.operation(installation(installation_id), request.data))
