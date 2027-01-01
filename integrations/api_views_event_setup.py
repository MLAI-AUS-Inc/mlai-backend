"""Service-only event reviews for verified Roo DMs."""
import logging
import re

from django.conf import settings
from rest_framework.parsers import JSONParser
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import HasIsolatedRooApiKey
from roo.permissions import MLAI_ADMIN_ROLES, active_slack_roster_role
from .services.luma_event_art import ArtError
from .services.luma_event_playbook import BriefError
from .services.luma_event_setup import PREFIX, ReviewError, dispatch
from .services.luma_event_writer import WriterError

logger = logging.getLogger(__name__)
ENVELOPE = {"slack_team_id", "slack_user_id", "channel_id", "event_id", "action"}


def _private_scope(data):
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ENVELOPE):
        return None
    user, team = data["slack_user_id"], data["slack_team_id"]
    channel, source = data["channel_id"], data["event_id"]
    chat = re.fullmatch(r"mlai-chat:[0-9a-f]{64}", source)
    if not (
        team == settings.COMMUNITY_CHAT_ROO_SLACK_WORKSPACE_ID
        and re.fullmatch(r"T[A-Z0-9]{1,29}", team)
        and re.fullmatch(r"[UW][A-Z0-9]{1,29}", user)
        and (chat or re.fullmatch(r"Ev[A-Za-z0-9]{1,96}", source))
        and (re.fullmatch(r"D[A-Z0-9]{1,29}", channel) or (chat and channel == "private-chat"))
        and active_slack_roster_role(user) in MLAI_ADMIN_ROLES
    ):
        return None
    return f"{PREFIX}{team}:{user}:{channel}"


class LumaEventSetupView(APIView):
    authentication_classes = []
    permission_classes = [HasIsolatedRooApiKey]
    parser_classes = [JSONParser]

    def post(self, request):
        if not settings.ROO_LUMA_EVENT_SETUP_ENABLED:
            return Response({"message": "Roo event setup is disabled."}, status=503)
        data = request.data
        scope = _private_scope(data)
        if not scope:
            return Response({"message": "Event setup is for active MLAI admins and committee members in a verified DM."}, status=403)
        action = data["action"]
        field = "details" if action == "preview" else "token"
        value = data.get(field)
        if (set(data) != ENVELOPE | {field} or action not in {"preview", "create", "publish"}
                or (field == "token" and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{16}", value)))):
            return Response({"message": "Send a new brief or the exact confirmation command."}, status=400)

        logger.info("Roo Luma %s actor=%s source=%s", action, data["slack_user_id"], data["event_id"])
        try:
            message = dispatch(scope, action, data["event_id"], value)
        except BriefError as error:
            return Response({"message": f"{error} Reply with “Event details …” to revise the preview."}, status=400)
        except ReviewError as error:
            return Response({"message": str(error)}, status=409)
        except (ArtError, WriterError) as error:
            return Response({"message": f"{error} Check the Australian AI calendar before retrying."}, status=503)
        except Exception as error:
            # Cache failures can occur either side of a mutation. Never log the
            # request, signed artwork URLs, provider response or exception text.
            logger.error("Roo Luma %s unavailable (%s)", action, type(error).__name__)
            return Response({"message": "I couldn't verify the result. Check the Australian AI calendar before retrying."}, status=503)
        return Response({"message": message})
