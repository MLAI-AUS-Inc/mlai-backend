"""The dedicated, single-tool MCP connector for one private Grok routine."""

import io
import secrets

from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import APIException, AuthenticationFailed, ParseError, PermissionDenied
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import grok_routine_link, grok_routine_transport, mcp_http
from .mcp import PROTOCOL_VERSIONS
from .policy import AgentPermissionDenied

TOOL = {
    "name": "reply_to_mlai_dm",
    "description": "Send the final text reply for the active MLAI private message. Use the "
                   "request_id from the triggering webhook and call once for that request.",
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
MODERN_PROTOCOL = "2026-07-28"


class ConnectorAuthentication(BaseAuthentication):
    """Authenticate only the explicitly configured connector, before parsing its body."""

    def authenticate(self, request):
        if request.headers.get("Origin"):
            raise PermissionDenied("Use the server-to-server connector.")
        secret = grok_routine_link.reply_token()
        scheme, _, value = get_authorization_header(request).partition(b" ")
        if (not secret or len(secret) < 32 or scheme.lower() != b"bearer" or len(value) > 4096
                or not secrets.compare_digest(value, secret.encode("utf-8"))):
            raise AuthenticationFailed("Routine authentication required.")
        return None

    def authenticate_header(self, request):
        return "Bearer"


class BoundedJSONParser(JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        # The functional limit is 12 KB UTF-8. A sender may JSON-escape Unicode.
        limit = 96 * 1024
        body = stream.read(limit + 1)
        if len(body) > limit:
            raise ParseError("Request body is too large.")
        return super().parse(io.BytesIO(body), media_type, parser_context)


def _error(rpc_id, code, message, status=200):
    return Response({"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}, status=status)


class GrokRoutineMCPView(APIView):
    authentication_classes = (ConnectorAuthentication,)
    permission_classes = ()
    parser_classes = (BoundedJSONParser,)
    renderer_classes = (JSONRenderer,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "agent_runtime"
    http_method_names = ("post",)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def post(self, request):
        message = request.data
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            return _error(None, -32600, "Invalid request", 400)
        if "id" not in message:
            return Response(status=202)
        rpc_id = message["id"]
        if type(rpc_id) not in (str, int):
            return _error(None, -32600, "Invalid request ID", 400)
        params = message.get("params", {})
        if not isinstance(params, dict):
            return _error(rpc_id, -32602, "Invalid parameters")
        method = message["method"]
        version = request.headers.get("MCP-Protocol-Version")
        modern = method == "server/discover" or version == MODERN_PROTOCOL
        if version and version not in (*PROTOCOL_VERSIONS, MODERN_PROTOCOL):
            return _error(rpc_id, -32602, "Unsupported protocol version", 400)
        if modern and not mcp_http.headers_match(request.headers, method, params):
            return _error(rpc_id, -32602, "Invalid protocol headers", 400)

        if method == "initialize":
            requested = params.get("protocolVersion")
            result = {"protocolVersion": requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                      "serverInfo": SERVER_INFO, "capabilities": {"tools": {}}}
        elif method == "server/discover":
            result = {"supportedVersions": [MODERN_PROTOCOL], "serverInfo": SERVER_INFO, "capabilities": {"tools": {}}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
            if modern:
                result.update(ttlMs=0, cacheScope="private")
        elif method == "tools/call":
            arguments = params.get("arguments")
            if (params.get("name") != TOOL["name"] or not isinstance(arguments, dict)
                    or set(arguments) != {"request_id", "text"}):
                return _error(rpc_id, -32602, "Invalid tool or arguments")
            try:
                grok_routine_transport.reply(arguments["request_id"], arguments["text"])
            except (APIException, AgentPermissionDenied):
                result = {"isError": True, "content": [{"type": "text", "text": "Reply unavailable for this request."}]}
            else:
                result = {"isError": False, "content": [{"type": "text", "text": "Reply received."}]}
        else:
            return _error(rpc_id, -32601, "Method not found")
        if modern:
            result["resultType"] = "complete"
        return Response({"jsonrpc": "2.0", "id": rpc_id, "result": result})
