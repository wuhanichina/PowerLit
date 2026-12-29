"""PowerLit 0.14 stdio bridge. The host supplies authentication and transport via post."""

import json
import sys

MAX_LINE = 65536  # UTF-8 bytes, excluding CRLF
METHODS = {"initialize", "notifications/initialized", "ping", "tools/list", "tools/call"}
# Required and optional fields. The authenticated gateway validates their values.
TOOLS = {
    "library_status": (set(), set()),
    "search": ({"query"}, {"field", "journal", "volume", "issue", "limit", "cursor"}),
    "get_paper": ({"id"}, set()),
    "evidence": ({"id", "query"}, {"section", "limit"}),
    "fetch": ({"id"}, set()),
    "context": ({"id"}, {"radius"}),
    "issue_stats": ({"queries", "scopes"}, {"limit"}),
    "list_papers": (set(), {"snapshot", "cursor", "limit"}),
    "read_papers": ({"snapshot", "papers"}, {"cursor", "limit"}),
}


def _require(condition):
    if not condition:
        raise ValueError("invalid")


def _object(entries):
    obj = dict(entries)
    _require(len(obj) == len(entries))
    return obj


def _arguments(name, args):
    required, optional = TOOLS[name]
    _require(type(args) is dict and required <= args.keys() <= required | optional)
    for key, value in args.items():
        if key in ("limit", "radius"):
            _require(type(value) is int)
        elif key == "queries":
            _require(type(value) is list and all(type(q) is str for q in value))
        elif key in ("papers", "scopes"):
            _require(type(value) is list)
            for item in value:
                _require(type(item) is dict and all(type(v) is str for v in item.values()))
                if key == "papers":
                    _require(item.keys() == {"paper_id", "version"})
                else:
                    _require({"journal", "volume"} <= item.keys() <= {"journal", "volume", "issue"})
        else:
            _require(type(value) is str)


def _params(method, params):
    _require(type(params) is dict and type(params.get("_meta", {})) is dict)
    fields = params.keys() - {"_meta"}
    if method == "initialize":
        _require(type(params.get("protocolVersion")) is str)
        _require(type(params.get("capabilities")) is dict)
        client = params.get("clientInfo")
        _require(
            type(client) is dict and all(type(client.get(k)) is str for k in ("name", "version"))
        )
    elif method == "tools/list":
        _require(fields <= {"cursor"} and type(params.get("cursor", "")) is str)
    elif method == "tools/call":
        _require(fields <= {"name", "arguments"} and type(params.get("name")) is str)
        _require(params["name"] in TOOLS)
        _arguments(params["name"], params.get("arguments", {}))
    else:
        _require(not fields)


def _advertised(result):
    tools = result["tools"]
    _require(type(tools) is list)
    safe = []
    seen = set()
    keys = ("name", "title", "description", "inputSchema", "outputSchema", "annotations")
    for item in tools:
        name = item.get("name")
        if name not in TOOLS:
            continue
        hints = item.get("annotations", {})
        _require(name not in seen and type(item["inputSchema"]) is dict)
        _require(hints.get("readOnlyHint") is True and hints.get("destructiveHint", False) is False)
        seen.add(name)
        # Authentication is handled by the host, not by the stdio client.
        safe.append({k: item[k] for k in keys if k in item})
    return {
        "tools": safe,
        **({"nextCursor": result["nextCursor"]} if "nextCursor" in result else {}),
    }


def _error(identifier, code, message):
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


def _dispatch(post, request):
    if (
        type(request) is not dict
        or request.get("jsonrpc") != "2.0"
        or type(request.get("method")) is not str
    ):
        return _error(None, -32600, "Invalid Request")
    method = request["method"]
    notification = "id" not in request
    identifier = request.get("id")
    if notification and method != "notifications/initialized":
        return None
    if not notification and (
        type(identifier) not in (str, int) or method == "notifications/initialized"
    ):
        return _error(None, -32600, "Invalid Request")
    if method not in METHODS:
        return _error(identifier, -32601, "Method not found")
    try:
        _require(request.keys() <= {"jsonrpc", "method", "params", "id"})
        _params(method, request.get("params", {}))
    except (ValueError, TypeError, KeyError):
        return None if notification else _error(identifier, -32602, "Invalid params")
    try:
        reply = post(request)
        if notification:
            return None
        _require(type(reply) is dict and reply.get("jsonrpc") == "2.0")
        _require(type(reply.get("id")) is type(identifier) and reply["id"] == identifier)
        _require(("result" in reply) != ("error" in reply))
        if "error" in reply:
            err = reply["error"]
            _require(type(err["code"]) is int and type(err["message"]) is str)
            return {"jsonrpc": "2.0", "id": identifier, "error": err}
        result = reply["result"]
        _require(type(result) is dict)
        if method == "tools/list":
            result = _advertised(result)
        return {"jsonrpc": "2.0", "id": identifier, "result": result}
    except Exception:  # noqa: BLE001 - the client must see only a generic protocol error.
        # The injected transport may raise exceptions containing secrets.
        return None if notification else _error(identifier, -32603, "Internal error")


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _reject(_):
    raise ValueError("invalid")


def main(post):
    """Serve newline-delimited JSON-RPC until EOF. Only protocol replies reach stdout."""
    source = getattr(sys.stdin, "buffer", sys.stdin)
    target = getattr(sys.stdout, "buffer", sys.stdout)
    while line := source.readline(MAX_LINE + 3):
        binary = isinstance(line, bytes)
        lf = b"\n" if binary else "\n"
        try:
            if len(line) > MAX_LINE + 2:
                while line and not line.endswith(lf):
                    line = source.readline(MAX_LINE + 3)
                raise ValueError("oversized")
            raw = line if binary else line.encode()
            _require(len(raw.removesuffix(b"\n").removesuffix(b"\r")) <= MAX_LINE)
            request = json.loads(
                raw.decode("utf-8-sig"), object_pairs_hook=_object, parse_constant=_reject
            )
            _encode(request)  # Reject unpaired surrogates and overflowing numbers.
        except (ValueError, RecursionError):
            response = _error(None, -32700, "Parse error")
        else:
            response = _dispatch(post, request)
        if response is None:
            continue
        try:
            payload = _encode(response)
        except (ValueError, TypeError, RecursionError):
            payload = _encode(_error(response["id"], -32603, "Internal error"))
        try:
            target.write(
                payload + b"\n" if hasattr(sys.stdout, "buffer") else payload.decode() + "\n"
            )
            target.flush()
        except OSError:
            return
