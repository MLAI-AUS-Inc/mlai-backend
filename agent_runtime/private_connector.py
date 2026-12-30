"""Shared stateless MCP protocol for authenticated private DM connectors."""

import io

from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import mcp_http
from .mcp import PROTOCOL_VERSIONS


MODERN_PROTOCOL = "2026-07-28"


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


class PrivateConnectorView(APIView):
    """Authenticated text tools with no session, browser origin or notification side effects."""
    authentication_classes = ()
    tools = ()
    server_info = {}

    permission_classes = ()
    parser_classes = (BoundedJSONParser,)
    renderer_classes = (JSONRenderer,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "agent_runtime"
    http_method_names = ("post",)

    def call_tool(self, scope, params):
        raise NotImplementedError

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
                      "serverInfo": self.server_info, "capabilities": {"tools": {}}}
        elif method == "server/discover":
            result = {"supportedVersions": [MODERN_PROTOCOL], "serverInfo": self.server_info, "capabilities": {"tools": {}}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": list(self.tools)}
            if modern:
                result.update(ttlMs=0, cacheScope="private")
        elif method == "tools/call":
            result = self.call_tool(request.auth, params)
            if result is None:
                return _error(rpc_id, -32602, "Invalid tool or arguments")
        else:
            return _error(rpc_id, -32601, "Method not found")
        if modern:
            result["resultType"] = "complete"
        return Response({"jsonrpc": "2.0", "id": rpc_id, "result": result})
