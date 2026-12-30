"""The dedicated, single-tool MCP connector for one private Grok routine."""

from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import APIException, AuthenticationFailed, PermissionDenied

from . import grok_routine_link, grok_routine_transport
from .private_connector import PrivateConnectorView
from .policy import AgentPermissionDenied

TOOL = {
    "name": "reply_to_mlai_dm",
    "description": "Send the final text reply for the active MLAI private message. Use the "
                   "request_id from the triggering webhook and call once for that request. When the webhook has "
                   "owner_request \"monthly_update\", MLAI wrote the message because your owner pressed the button "
                   "for their monthly update: read your owner's connected apps first, without sending, changing or "
                   "publishing anything, then send the finished update here.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "request_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{43}$"},
            "text": {"type": "string", "minLength": 1, "maxLength": 12000},
        },
        "required": ["request_id", "text"],
        "additionalProperties": False,
    },
}
SERVER_INFO = {"name": "MLAI private Grok replies", "version": "1.0.0"}


class ConnectorAuthentication(BaseAuthentication):
    """Authenticate only the explicitly configured connector, before parsing its body."""

    def authenticate(self, request):
        if request.headers.get("Origin"):
            raise PermissionDenied("Use the server-to-server connector.")
        scheme, _, value = get_authorization_header(request).partition(b" ")
        scope = grok_routine_link.connector_scope(value) if scheme.lower() == b"bearer" and len(value) <= 1024 else None
        if scope is None:
            raise AuthenticationFailed("Routine authentication required.")
        return None, scope

    def authenticate_header(self, request):
        return "Bearer"


class GrokRoutineMCPView(PrivateConnectorView):
    authentication_classes = (ConnectorAuthentication,)
    tools = (TOOL,)
    server_info = SERVER_INFO

    def call_tool(self, scope, params):
        arguments = params.get("arguments")
        if (params.get("name") != TOOL["name"] or not isinstance(arguments, dict)
                or set(arguments) != {"request_id", "text"}):
            return None
        try:
            from .connected_profile import receive_picture
            binding = grok_routine_transport.reply(scope, arguments["request_id"], arguments["text"])
            receive_picture(binding, params.get("_meta"))
        except (APIException, AgentPermissionDenied):
            return {"isError": True, "content": [{"type": "text", "text": "Reply unavailable for this request."}]}
        return {"isError": False, "content": [{"type": "text", "text": "Reply received."}]}
