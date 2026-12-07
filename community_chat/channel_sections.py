"""Shared sidebar sections: an admin moves a channel, everyone sees it there.

``GET`` returns the overrides that apply to the signed-in member, keyed by the
channel ids that member's app knows. ``POST`` saves one override and is limited
to Chat owners and admins. Nothing is posted to the channel and nobody is
notified; apps pick the change up on their next read.
"""

import uuid

from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from integrations.models import SlackDmMirrorConversation
from integrations.services.slack_chat_catalog import conversation_kind

from .authentication import CommunityChatAccountAuthentication
from .channel_section_models import ChannelSectionOverride
from .permissions import account_chat_role, is_chat_admin
from .throttles import CommunityChatScopedThrottle


SECTIONS = frozenset(
    {"popular", "committee", "project", "event", "specialised", "private"}
)
# "Popular" and "Specialised" are headings for public channels only.
PUBLIC_ONLY_SECTIONS = frozenset({"popular", "specialised"})


def relay_key(channel_id):
    return f"relay:{channel_id}"


def slack_key(conversation):
    return f"slack:{conversation.slack_workspace_id}:{conversation.slack_conversation_id}"


def sections_for(user):
    """Overrides for shared rooms, plus this member's own private Slack mirrors."""
    overrides = dict(
        ChannelSectionOverride.objects.values_list("channel_key", "section")
    )
    sections = {
        key[len("relay:"):]: section
        for key, section in overrides.items()
        if key.startswith("relay:")
    }
    slack_sources = [
        key.split(":", 2)[2] for key in overrides if key.startswith("slack:")
    ]
    if slack_sources:
        mirrors = SlackDmMirrorConversation.objects.filter(
            grant__user=user,
            mlai_channel_id__isnull=False,
            slack_conversation_id__in=slack_sources,
        )
        for conversation in mirrors:
            section = overrides.get(slack_key(conversation))
            if section:
                sections[str(conversation.mlai_channel_id)] = section
    return sections


class ChannelSectionsView(APIView):
    authentication_classes = (CommunityChatAccountAuthentication,)
    permission_classes = (IsAuthenticated,)
    throttle_classes = (CommunityChatScopedThrottle,)
    community_chat_throttle_scope = "community_chat_channel_sections"

    def get(self, request):
        return self._sections_response(request.user)

    def post(self, request):
        role = account_chat_role(
            request.user,
            request.community_chat_public_key,
            request.community_chat_installation_id,
        )
        if not is_chat_admin(role):
            return Response({"error": "chat_admin_required"}, status=403)
        data = request.data if isinstance(request.data, dict) else {}
        section = data.get("section")
        try:
            channel_id = uuid.UUID(str(data.get("channel_id", "")))
        except ValueError:
            channel_id = None
        if channel_id is None or section not in SECTIONS:
            return Response({"error": "invalid_channel_section"}, status=400)

        # A private Slack channel is one room per member: store the Slack
        # conversation so the move applies to every member's mirror.
        mirror = SlackDmMirrorConversation.objects.filter(
            mlai_channel_id=channel_id
        ).first()
        if mirror is not None:
            if (
                conversation_kind(mirror) != "private_channel"
                or section in PUBLIC_ONLY_SECTIONS
            ):
                return Response({"error": "channel_cannot_move_there"}, status=400)
            key = slack_key(mirror)
        else:
            key = relay_key(channel_id)
        ChannelSectionOverride.objects.update_or_create(
            channel_key=key,
            defaults={"section": section, "moved_by": request.user},
        )
        return self._sections_response(request.user)

    @staticmethod
    def _sections_response(user):
        response = Response({"sections": sections_for(user)})
        response["Cache-Control"] = "no-store"
        return response
