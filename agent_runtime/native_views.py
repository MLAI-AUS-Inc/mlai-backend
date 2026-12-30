"""Owner management and private registry for the separately gated Dot pilot."""

import secrets
from urllib.parse import urlsplit

from django.conf import settings
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import AuthenticationFailed, NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from .authentication import OwnerAuthentication, bearer_value
from .models import AgentEnrollment, AgentInstallation
from . import bridge_signin, dot_interactions, dot_matrix, grok_routine_link, native_installations, native_providers, native_sources, private_inbox_link, serializers as schema
from .native_reactions import validate_reaction
from .views import RuntimeView


class NativeOwnerView(RuntimeView):
    """Read disabled setup without consulting an uncreated runtime schema."""
    authentication_classes = (OwnerAuthentication,)

    def initial(self, request, *args, **kwargs):
        # Deliberately skip RuntimeView's feature gate; mutations enforce their own.
        if len(request.body) > 32 * 1024:
            raise ValidationError("Request is too large.")
        APIView.initial(self, request, *args, **kwargs)
        if not request.user or not request.user.is_authenticated or not request.user.is_active:
            raise PermissionDenied("Sign in to your MLAI account.")


class NativeAppsView(NativeOwnerView):
    def get(self, request):
        return Response(native_installations.catalog(request.user, relay_url=request.query_params.get("relay_url")))


class NativeInstallationsView(NativeOwnerView):
    def get(self, request):
        community, _ = native_sources.community_config(request.query_params.get("community"))
        if not getattr(settings, "AGENT_RUNTIME_ENABLED", False):
            return Response({"community_id": community, "installations": [],
                "limits": {"personal_limit": native_installations.personal_limit(),
                           "personal_used": 0}})
        rows = AgentInstallation.objects.filter(owner=request.user, community_id=community,
            app_id__in=native_providers.NATIVE_APP_IDS).select_related("owner_device").order_by("-created_at")
        # Revoked public identities remain owner-visible tombstones so search
        # results cannot mistake them for ordinary users when directory data is absent.
        return Response({"community_id": community,
            "installations": [native_installations.installation_payload(row) for row in rows],
            "limits": native_installations.limits(request.user, community)})


class NativeEnrollmentView(NativeOwnerView):
    def post(self, request):
        data = schema.validated(schema.EnrollmentSerializer, request.data)
        row = native_installations.enroll(request.user, data)
        return Response(native_installations.enrollment_payload(row), status=201)


class NativeEnrollmentDetailView(NativeOwnerView):
    def get(self, request, enrollment_id):
        native_sources.require_native()
        row = get_object_or_404(AgentEnrollment.objects.select_related("installation__owner_device"),
                               pk=enrollment_id, installation__owner=request.user)
        return Response(native_installations.enrollment_payload(row))


class NativeEnrollmentConfirmView(NativeOwnerView):
    def post(self, request, enrollment_id):
        data = schema.validated(schema.EnrollmentConfirmSerializer, request.data)
        row = native_installations.confirm(request.user, enrollment_id, **data)
        return Response(native_installations.installation_payload(row))


class NativeInstallationStateView(NativeOwnerView):
    def post(self, request, installation_id):
        native_sources.require_native()
        data = schema.validated(schema.InstallationStateSerializer, request.data)
        row = native_installations.change_state(request.user, installation_id, data["state"])
        return Response(native_installations.installation_payload(row))


class NativeInstallationRenewView(NativeOwnerView):
    """Start an owner-signed renewal; confirm it through the enrollment confirm route."""

    def post(self, request, installation_id):
        schema.validated(schema.EmptySerializer, request.data)
        row = native_installations.start_renewal(request.user, installation_id)
        return Response(native_installations.enrollment_payload(row), status=201)


class NativeAdminInstallationsView(NativeOwnerView):
    """Chat owners and admins: every Dot in the community."""

    def get(self, request):
        from . import native_admin
        community, _ = native_sources.community_config(request.query_params.get("community"))
        return Response({"community_id": community, "is_admin": native_admin.is_chat_admin(request.user),
                         "installations": native_admin.list_installations(request.user, community)
                         if native_admin.is_chat_admin(request.user) else []})


class NativeAdminInstallationActionView(NativeOwnerView):
    """Suspend, restore or remove one Dot as a Chat owner or admin."""

    def post(self, request, installation_id, action):
        from . import native_admin
        schema.validated(schema.EmptySerializer, request.data)
        operation = {"suspend": native_admin.suspend, "restore": native_admin.restore,
                     "remove": native_admin.remove}.get(action)
        if operation is None:
            raise ValidationError("Unknown agent action.")
        native_admin.require_admin(request.user)
        get_object_or_404(AgentInstallation, pk=installation_id)
        return Response(operation(request.user, installation_id))


class NativeAdminActivityView(NativeOwnerView):
    """Chat owners and admins: one Dot's recent activity, ids only."""

    def get(self, request, installation_id):
        from . import native_admin
        native_admin.require_admin(request.user)
        get_object_or_404(AgentInstallation, pk=installation_id)
        return Response({"activity": native_admin.activity(request.user, installation_id)})


class NativeInstallationPictureView(NativeOwnerView):
    """Owner-chosen avatar for their personal Dot, uploaded to MLAI Chat media first."""

    def post(self, request, installation_id):
        data = schema.validated(schema.PictureSerializer, request.data)
        expected = {k: data[k] for k in ("binding_revision", "preference_revision") if k in data}
        if expected:
            key = request.headers.get("X-MLAI-Public-Key", "")
            if not native_crypto_public_key(key):
                raise PermissionDenied("Use a verified MLAI Chat device.")
            native_sources.current_device(request.user, public_key=key)
        row = native_installations.set_picture(request.user, installation_id, data["picture"], expected_profile=expected or None)
        return Response(native_installations.installation_payload(row))


class NativePersonalMentionView(NativeOwnerView):
    """Submit identifiers for an owner's signed, per-message context consent."""

    def post(self, request, installation_id):
        from . import native_invocations, personal_context
        data = schema.validated(schema.PersonalMentionSerializer, request.data)
        row = personal_context.submit(request.user, installation_id, data)
        return Response(native_invocations.payload(row), status=202)


# Only a qualified transport can reach the native conversation route.
# Catalog entries alone confer no access.
NATIVE_CONVERSATION_TRANSPORTS = dict.fromkeys(native_providers.PERSONAL_APP_IDS, dot_matrix)


class NativeConversationView(NativeOwnerView):
    """Read and act in a native conversation belonging to the signed-in owner."""

    def conversation(self, request, installation_id, channel_id):
        native_sources.require_native()
        invited = private_inbox_link.candidate_providers(request.user.pk)
        installation = get_object_or_404(
            AgentInstallation,
            pk=installation_id,
            owner=request.user,
            app_id__in=tuple(app_id for app_id in NATIVE_CONVERSATION_TRANSPORTS
                             if app_id == "openai-dot" or app_id in invited
                             or native_providers.private_dm_available(app_id, request.user.pk)
                             or (app_id == "grok-bot" and grok_routine_link.candidate_owner(request.user.pk))),
        )
        if (installation.app_id != "openai-dot" and not native_providers.private_dm_available(
                installation.app_id, request.user.pk, getattr(installation, "community_id", None))):
            raise NotFound()
        # Bind the authenticated MLAI account to one of its verified devices.
        key = request.headers.get("X-MLAI-Public-Key", "")
        if not native_crypto_public_key(key):
            raise PermissionDenied("Use a verified MLAI Chat device.")
        native_sources.current_device(request.user, public_key=key)
        self.installation = installation
        if private_inbox_link.serves(installation):
            from . import private_inbox_transport
            self.routine = True
            return private_inbox_transport, private_inbox_link.binding(installation, channel_id)
        self.routine = grok_routine_link.serves(installation)
        if self.routine:
            from . import grok_routine_transport
            return grok_routine_transport, grok_routine_link.binding(installation, channel_id)
        transport = NATIVE_CONVERSATION_TRANSPORTS[installation.app_id]
        return transport, transport.available_room(installation, channel_id)

    def get(self, request, installation_id, channel_id):
        transport, binding = self.conversation(request, installation_id, channel_id)
        rich = request.query_params.get("presentation") == "2"
        before = request.query_params.get("before")
        if before is not None and not rich:
            raise ValidationError("Use the paginated conversation format.")
        result = transport.recent_messages(binding, before, rich=True) if rich else transport.recent_messages(binding)
        if self.routine and rich:
            result["reaction_mode"] = "private"
        state = "connected" if self.routine else bridge_signin.connection(self.installation)
        if state is not None:
            # Lets the DM show "disconnected" and Reconnect instead of silence.
            result["connection"] = state
        return Response(result)

    def post(self, request, installation_id, channel_id):
        data = request.data
        if not isinstance(data, dict) or set(data) - {"binding_revision"} not in (
                {"text", "transaction_id"}, {"text", "transaction_id", "reply_to"},
                {"reaction_to", "emoji", "transaction_id"}, {"event_id", "choice"}):
            raise ValidationError("Choose a message, reaction or question.")
        transport, binding = self.conversation(request, installation_id, channel_id)
        if (self.installation.app_id in native_providers.PRIVATE_AGENTS or "binding_revision" in data
                or "reply_to" in data or "reaction_to" in data):
            dot_matrix.require_revision(binding, data.get("binding_revision"))
        if not self.routine:
            bridge_signin.require_connected(self.installation)
        if "reaction_to" in data:
            validate_reaction(data["emoji"], data["transaction_id"])
            react = transport.react if self.routine else dot_interactions.react
            result = react(binding, data["reaction_to"], data["emoji"], data["transaction_id"])
        elif "reply_to" in data:
            if self.routine or not isinstance(data["reply_to"], str):
                raise ValidationError("This message cannot be replied to here.")
            result = transport.send_text(binding, data["text"], data["transaction_id"], reply_to=data["reply_to"])
        elif "text" in data:
            result = transport.send_text(binding, data["text"], data["transaction_id"])
        else:
            if self.routine:
                raise ValidationError("This private connector supports text only.")
            result = transport.vote(binding, data["event_id"], data["choice"], binding_revision=data.get("binding_revision"))
        return Response(result, status=202)


class NativeConversationMediaView(NativeConversationView):
    """Read a single attachment after checking the private conversation on every request."""
    http_method_names = ["get", "head", "options"]

    def get(self, request, installation_id, channel_id):
        from . import dot_assets
        _, binding = self.conversation(request, installation_id, channel_id)
        dot_matrix.require_revision(binding, request.query_params.get("binding_revision"))
        if self.routine:
            raise NotFound()
        return dot_assets.serve(binding, request.query_params.get("event_id"), request.headers.get("Range"))


class NativeRegistryView(APIView):
    """Keeps bot tombstones available even when the operator stops native work.

    Relay cache contract: registered=true is permanent for a key. Installations
    are never deleted or re-keyed; revocation retains their tombstones. Keys are
    generated server-side in native_installations.enroll, never from client input.
    MLAI Chat's crates/buzz-relay/src/native_agent.rs caches agent verdicts for
    24 hours and ordinary verdicts for up to ten minutes. Change that cache
    policy before changing either invariant.
    """
    authentication_classes = ()
    permission_classes = ()
    # Internal service classification is on ordinary relay admission/fanout.
    # Charging it to the public 60/min agent bucket would block human chat.
    throttle_classes = ()

    def get(self, request, public_key):
        expected = str(getattr(settings, "AGENT_RUNTIME_NATIVE_REGISTRY_KEY", ""))
        if len(expected) < 32 or not secrets.compare_digest(bearer_value(request), expected):
            raise AuthenticationFailed("Registry credential is invalid.")
        if not native_crypto_public_key(public_key):
            raise ValidationError("Invalid public key.")
        # Classification is global and grants no native operation access. Shared
        # relay hosts may serve communities outside the enrollment allowlist.
        relay = canonical_registry_relay(request.query_params.get("relay_url"))
        # All native keys remain agent keys forever, including expired reservations.
        registered = AgentInstallation.objects.filter(public_key=public_key, community_id__isnull=False).exists()
        response = Response({"public_key": public_key, "relay_url": relay, "registered": registered})
        installation = AgentInstallation.objects.filter(public_key=public_key, community_id__isnull=False).first() if registered else None
        if getattr(installation, "app_id", None) in native_providers.NATIVE_APP_IDS:
            response.data["app_id"] = installation.app_id
        response["Cache-Control"] = "no-store"
        return response


def native_crypto_public_key(value):
    from community_chat.nostr import PUBLIC_KEY_RE
    return isinstance(value, str) and PUBLIC_KEY_RE.fullmatch(value) is not None


def canonical_registry_relay(value):
    raw = str(value or "")
    if raw.startswith("wss://"):
        raw = "https://" + raw[6:]
    try:
        parts = urlsplit(raw)
        if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
                or parts.path not in {"", "/"} or parts.query or parts.fragment):
            raise ValueError()
    except ValueError as exc:
        raise ValidationError("Registry requires a canonical relay origin.") from exc
    return raw.rstrip("/")
