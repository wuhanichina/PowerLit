"""OAuth and membership management for the read-only MCP endpoint."""

import json
import logging
import socket
from pathlib import Path
from urllib.parse import urlencode

from flask import Flask, Response, jsonify, redirect, request, send_from_directory
from werkzeug.exceptions import HTTPException

from powerlit_mcp.catalog import owner as powerlit_tools

from . import evidence, member
from . import grants as g
from . import settings as cfg
from .grants import BASE, ISSUER, ORIGIN, RESOURCE, Problem, require

logger = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "web"
VERSIONS = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26"]
INFO = {"name": "powerlit", "title": "PowerLit", "version": "1.0.0"}
CAPS = {"tools": {"listChanged": False}}
CHALLENGE = f'Bearer resource_metadata="{ORIGIN}{g.PRM}", scope="{g.READ}"'
DEVICE_PATHS = {resource.removeprefix(ORIGIN): resource for resource in g.DEVICE_RESOURCES.values()}
PRM_PREFIX = "/.well-known/oauth-protected-resource"
BATCH_SOCKET = str(cfg.BATCH)
MAX_LINE = 1024 * 1024
BATCH_FIELDS = {
    "catalog.list_papers": {"snapshot", "cursor", "limit"},
    "read_papers": {"snapshot", "papers", "cursor", "limit"},
}
FIELDS = {
    **BATCH_FIELDS,
    "catalog.search": {
        "field",
        "query",
        "limit",
        "cursor",
        "journal",
        "volume",
        "issue",
        "scopes",
        "queries",
    },
    "catalog.describe": {"paper_id", "version"},
    "search": {"paper_id", "version", "query", "section", "limit"},
    "fetch": {"paper_id", "version", "part"},
    "context": {"paper_id", "version", "part", "radius"},
}
SAFE_ERRORS = {
    "metadata_only",
    "passage_id_required",
    "stale",
    "stale_cursor",
    "scope_changed",
    "stale_snapshot",
    "response_too_large",
    "catalog_unavailable",
    "statistics_timeout",
    "version_unavailable",
    "invalid_request",
    "invalid_evidence",
    "service_unavailable",
}


def unix_channel(packet):
    """Only new operations use the parallel reader. Never replay a cursor on another service."""
    if packet["tool"] not in BATCH_FIELDS:
        return evidence.unix_authorized(packet)
    if (
        packet["v"] != 2
        or packet["project"]
        or packet["agent"]
        or packet["task"]
        or packet["operation"] != ("select" if packet["tool"] == "catalog.list_papers" else "read")
    ):
        raise ValueError("invalid_request")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(15)
        client.connect(BATCH_SOCKET)
        if not evidence.peer(client):
            raise ValueError("service_unavailable")
        client.sendall(json.dumps(packet, separators=(",", ":")).encode() + b"\n")
        with client.makefile("rb") as stream:
            line = stream.readline(MAX_LINE + 1)
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            raise ValueError("invalid_evidence")
        return json.loads(line)


def source(channel, who, payload):
    tool = payload.get("tool")
    if tool not in FIELDS or not set(payload) <= FIELDS[tool] | {"tool"}:
        raise ValueError("invalid_request")
    operation = "select" if tool.startswith("catalog.") else "read"
    return channel(
        dict(v=2, subject=who, project="", agent="", task="", operation=operation, **payload)
    )


def unique(form):
    require(all(len(form.getlist(k)) == 1 for k in form))
    return form.to_dict()


def obj():
    data = request.get_json()
    require(type(data) is dict)
    return data


def app_for(file, hub, channel):
    """file stores only grants. hub is the local identity database."""
    member.init(hub)
    g.init(file)
    app = Flask(__name__, static_folder=None)
    app.config.update(MAX_CONTENT_LENGTH=32768, TRUSTED_HOSTS=[cfg.HOST])
    app.json.ensure_ascii = False
    app.json.sort_keys = False

    @app.before_request
    def check():
        if request.path in DEVICE_PATHS:
            header = request.headers.get("Authorization", "")
            require(header[:7].lower() == "bearer ", "invalid_token", 401)
            g.access(file, hub, header[7:], DEVICE_PATHS[request.path])
            if request.method != "POST":
                return Response("", 405, {"Allow": "POST"})
        if request.path != BASE + "/oauth/authorize":
            require(not request.query_string)
        if request.method == "POST":
            if request.path == BASE + "/owner":
                require(
                    request.headers.get("Origin") == ORIGIN
                    and request.headers.get("X-PowerLit") == "v1"
                    and request.headers.get("Sec-Fetch-Site", "same-origin") == "same-origin"
                    and not request.headers.get("Authorization"),
                    "owner_required",
                    403,
                )
            else:
                require(
                    request.headers.get("Origin", "") in ("", "https://chatgpt.com", ORIGIN),
                    "origin_denied",
                    403,
                )
                if (
                    request.path not in (BASE + "/mcp", BASE + "/grok/mcp")
                    and request.path not in DEVICE_PATHS
                ):
                    require(not request.headers.get("Authorization"), "invalid_client")
            forms = request.path in (BASE + "/oauth/token", BASE + "/oauth/revoke")
            require(
                request.mimetype
                == ("application/x-www-form-urlencoded" if forms else "application/json"),
                "invalid_request",
                415,
            )

    @app.after_request
    def protect(resp):
        resp.headers.update(
            {
                "Cache-Control": "private, no-store",
                "Pragma": "no-cache",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                "img-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
                "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            }
        )
        if request.path in DEVICE_PATHS and resp.status_code == 401:
            resp.headers["WWW-Authenticate"] = CHALLENGE.replace(g.PRM, PRM_PREFIX + request.path)
        elif request.path == BASE + "/grok/mcp":
            resp.headers["WWW-Authenticate"] = CHALLENGE.replace(g.PRM, g.GROK_PRM)
        elif request.path == BASE + "/mcp" and resp.status_code == 401:
            resp.headers["WWW-Authenticate"] = CHALLENGE + (
                ', error="invalid_token"' if request.headers.get("Authorization") else ""
            )
        elif request.path == BASE + "/mcp" and not request.headers.get("Authorization"):
            resp.headers["WWW-Authenticate"] = CHALLENGE
        return resp

    @app.errorhandler(Problem)
    def err(exc):
        # Only static operation names and internal error labels, never URLs, headers, arguments or tokens.
        logger.info("PowerLit %s %s", request.endpoint, str(exc))
        return jsonify(error=str(exc)), exc.status

    @app.errorhandler(HTTPException)
    def invalid(exc):
        return jsonify(error="invalid_request"), exc.code

    @app.errorhandler(Exception)
    def unavailable(exc):
        logger.warning("PowerLit %s unavailable (%s)", request.endpoint, type(exc).__name__)
        return jsonify(error="temporarily_unavailable"), 503

    @app.get(g.GROK_PRM)
    def grok_metadata():
        return jsonify(
            resource=g.GROK_RESOURCE,
            resource_name="PowerLit",
            authorization_servers=[ISSUER],
            scopes_supported=[g.READ],
            bearer_methods_supported=["header"],
        )

    @app.get(PRM_PREFIX + BASE + "/claude/mcp")
    @app.get(PRM_PREFIX + BASE + "/gemini/mcp")
    @app.get(g.PRM)
    def resource_metadata():
        resource = ORIGIN + request.path.removeprefix(PRM_PREFIX)
        return jsonify(
            resource=resource,
            resource_name="PowerLit",
            authorization_servers=[ISSUER],
            scopes_supported=[g.READ],
            bearer_methods_supported=["header"],
        )

    @app.get(g.ASM)
    def auth_metadata():
        return jsonify(
            issuer=ISSUER,
            authorization_endpoint=ISSUER + "/oauth/authorize",
            token_endpoint=ISSUER + "/oauth/token",
            registration_endpoint=ISSUER + "/oauth/register",
            revocation_endpoint=ISSUER + "/oauth/revoke",
            response_types_supported=["code"],
            grant_types_supported=["authorization_code", "refresh_token"],
            response_modes_supported=["query"],
            code_challenge_methods_supported=["S256"],
            scopes_supported=g.SCOPES,
            token_endpoint_auth_methods_supported=["none"],
            revocation_endpoint_auth_methods_supported=["none"],
            client_id_metadata_document_supported=True,
            authorization_response_iss_parameter_supported=True,
        )

    @app.post(BASE + "/oauth/register")
    def register():
        return jsonify(g.register(file, obj())), 201

    @app.get(BASE + "/oauth/authorize")
    def authorize():
        handle, binding = g.begin(file, unique(request.args))
        resp = redirect(BASE + "/#connect=" + handle, 303)
        resp.set_cookie(
            g.BIND_COOKIE,
            binding,
            secure=True,
            httponly=True,
            samesite="Lax",
            path=BASE + "/",
            max_age=600,
        )
        return resp

    @app.post(BASE + "/oauth/token")
    def token():
        return jsonify(g.exchange(file, hub, unique(request.form)))

    @app.post(BASE + "/oauth/revoke")
    def revoke():
        g.revoke(file, unique(request.form))
        return "", 200

    @app.get(BASE + "/")
    @app.get(BASE + "/<asset>")
    def assets(asset="index.html"):
        if asset == "mcp":
            return Response("", 405, {"Allow": "POST", "WWW-Authenticate": CHALLENGE})
        require(asset in ("index.html", "owner.js", "owner.css"), "not_found", 404)
        return send_from_directory(STATIC, asset)

    @app.post(BASE + "/owner")
    def owner_settings():
        from .pair import action

        mode = obj().get("action")
        if mode in ("register", "login"):
            return member.identify(hub, obj())
        if mode in ("members", "accept", "reject", "withdraw"):
            return member.manage(hub, file, obj())
        if mode in ("start", "finish", "logout"):
            if mode == "logout":
                member.logout(hub)
            response = action(hub, mode)
            if mode == "logout" or (mode == "finish" and response.get_json().get("ok")):
                response.delete_cookie(g.READER_COOKIE, secure=True, path="/")
            return response
        reader_cookie = request.cookies.get(g.READER_COOKIE, "")
        reader = g.reader(hub, cookie=reader_cookie) if reader_cookie else None
        if reader_cookie and not reader:
            raise Problem("reader_session_expired", 403)
        who = reader[0] if reader else g.owner(hub, cookie=request.cookies.get(g.HUB_COOKIE, ""))
        identity = {
            "role": "trusted_reader" if reader else "owner",
            "valid_until": reader[1] if reader else None,
        }
        data = obj()
        mode = data.get("action")
        if mode == "list":
            return jsonify(connections=g.manage(file, who), **identity)
        if mode == "revoke":
            require(data.get("confirm") is True and isinstance(data.get("id"), str))
            return jsonify(connections=g.manage(file, who, data["id"]), **identity)
        require(mode in ("review", "approve", "deny"))
        if mode == "approve":
            require(data.get("confirm") is True)
        result = g.consent(
            file,
            who,
            request.cookies.get(g.BIND_COOKIE, ""),
            data.get("request"),
            mode,
            trusted=bool(reader),
        )
        if mode == "review":
            return jsonify(result | identity)
        resp = jsonify(redirect=result.pop("destination") + "?" + urlencode(result))
        resp.delete_cookie(
            g.BIND_COOKIE, path=BASE + "/", httponly=True, secure=True, samesite="Lax"
        )
        return resp

    @app.get(BASE + "/grok/mcp")
    def no_stream():
        return Response("", 405, {"Allow": "POST"})

    @app.post(BASE + "/claude/mcp")
    @app.post(BASE + "/gemini/mcp")
    @app.post(BASE + "/grok/mcp")
    @app.post(BASE + "/mcp")
    def mcp():
        is_grok = request.path == BASE + "/grok/mcp"
        resource = g.GROK_RESOURCE if is_grok else DEVICE_PATHS.get(request.path, RESOURCE)
        if is_grok:
            head = request.headers.get("Authorization", "")
            require(head[:7].lower() == "bearer ", "invalid_token", 401)
            g.access(file, hub, head[7:], resource)
        msg = obj()
        method = msg.get("method")
        params = msg.get("params", {})
        require(msg.get("jsonrpc") == "2.0" and isinstance(method, str) and type(params) is dict)
        require(request.headers.get("Mcp-Method", method) == method)
        if "id" not in msg and method.startswith("notifications/"):
            return "", 202
        require(type(msg.get("id")) in (str, int))

        def result(**kwargs):
            return jsonify(jsonrpc="2.0", id=msg["id"], result=kwargs)

        def failure(code, why, **data):
            return jsonify(
                jsonrpc="2.0", id=msg["id"], error={"code": code, "message": why, "data": data}
            )

        version = request.headers.get("MCP-Protocol-Version")
        if version and version not in VERSIONS:
            return failure(
                -32022, "Unsupported protocol version", supported=VERSIONS, requested=version
            )
        if method == "initialize":
            chosen = params.get("protocolVersion")
            return result(
                serverInfo=INFO,
                capabilities=CAPS,
                protocolVersion=chosen if chosen in VERSIONS else "2025-11-25",
            )
        if method == "server/discover":
            return result(
                serverInfo=INFO,
                capabilities=CAPS,
                protocolVersion=VERSIONS[0],
                supportedVersions=VERSIONS,
                supportedProtocolVersions=VERSIONS,
            )
        if method == "ping":
            return result()
        if method == "tools/list":
            return result(tools=powerlit_tools.tools())
        if method != "tools/call":
            return failure(-32601, "Method not found")
        header = request.headers.get("Authorization", "")
        require(header[:7].lower() == "bearer ", "invalid_token", 401)
        raw = header[7:]
        active = g.access(file, hub, raw, resource)
        name = params.get("name")
        if not isinstance(name, str) or name not in powerlit_tools.DEFS:
            return failure(-32602, "Unknown tool")
        require(request.headers.get("Mcp-Name", name) == name)
        is_member = bool(g.reader(hub, subject=active["owner"]))
        if not is_member:
            g.owner(hub, subject=active["owner"])

        def query(payload):
            g.access(file, hub, raw, resource)
            return source(
                evidence.member_channel if is_member else channel, active["owner"], payload
            )

        try:
            answer = powerlit_tools.call(
                name,
                params.get("arguments", {}),
                query,
                options=powerlit_tools.Options(authors=cfg.AUTHORS),
            )
            if name == "library_status" and g.reader(hub, subject=active["owner"]):
                answer["scope"] = "shared_research_library"
            data = json.dumps(answer, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            # Bound the source JSON, before MCP wraps it as both text and structured content.
            limit = MAX_LINE if name in ("list_papers", "read_papers") else 192000
            if len(data.encode()) > limit:
                raise ValueError("unavailable")
        except Problem:
            raise
        except Exception as exc:  # noqa: BLE001 - do not expose upstream exception details.
            reason = (
                str(exc) if type(exc) is ValueError and str(exc) in SAFE_ERRORS else "unavailable"
            )
            logger.info("PowerLit %s %s", name, reason)
            return result(isError=True, content=[{"type": "text", "text": reason}])
        # Revocation during retrieval or catalogue fan-out must prevent disclosure.
        g.access(file, hub, raw, resource)
        with g.connect(file, True) as db:
            updated = db.execute(
                """UPDATE grants SET last_used=?,calls=calls+1
                                  WHERE id=? AND revoked IS NULL AND deadline>?""",
                (g.now(), active["id"], g.now()),
            )
            require(updated.rowcount == 1, "invalid_token", 401)
        return result(
            isError=False, content=[{"type": "text", "text": data}], structuredContent=answer
        )

    return app
