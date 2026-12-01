"""Shared validation for the stdio supervisor and direct MCP adapter."""

import math

NOTIFICATIONS = frozenset({"notifications/initialized", "notifications/cancelled"})


def rpc_error(code, message, request_id=None):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def invalid_request(message):
    if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
            or not isinstance(message.get("method"), str) or not message["method"]):
        return rpc_error(-32600, "Invalid Request")
    if "id" in message:
        request_id = message["id"]
        valid_id = type(request_id) in (str, int) or (
            type(request_id) is float and math.isfinite(request_id))
        if not valid_id or message["method"] in NOTIFICATIONS:
            return rpc_error(-32600, "Invalid Request")
    return None


def valid_initialize(params):
    if not isinstance(params, dict):
        return False
    client = params.get("clientInfo")
    return (isinstance(params.get("protocolVersion"), str) and bool(params["protocolVersion"])
            and isinstance(params.get("capabilities"), dict)
            and isinstance(client, dict)
            and all(isinstance(client.get(key), str) for key in ("name", "version")))
