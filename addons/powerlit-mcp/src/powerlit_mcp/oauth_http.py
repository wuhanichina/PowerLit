"""Request checks for the loopback listener, optionally behind an HTTPS reverse proxy."""

import re
from urllib.parse import parse_qsl

from starlette.requests import Request
from starlette.responses import JSONResponse

from .oauth import Provider
from .permissions import Store


def oauth_app(library, port, *, issuer=None):
    from .server import make_server

    provider = Provider(Store(library.cfg.access_db), port, issuer=issuer)
    mcp = make_server(library, provider=provider)
    mcp.custom_route("/consent", methods=["GET", "POST"])(provider.consent)
    app = mcp.streamable_http_app()

    async def guarded(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        request = Request(scope, receive)
        path = scope["path"]
        post = scope["method"] == "POST"

        async def reject(error="invalid_request"):
            return await JSONResponse({"error": error}, 400, headers={"Cache-Control": "no-store"})(
                scope, receive, send
            )

        if (
            request.headers.getlist("host") != [f"127.0.0.1:{port}"]
            or len(request.headers.getlist("authorization")) > 1
            or len(request.headers.getlist("origin")) > 1
            or request.headers.get("origin", provider.origin) != provider.origin
        ):
            return await reject()
        if path == "/mcp" and scope["query_string"]:
            return await reject()
        if (
            path not in {"/authorize", "/token", "/revoke", "/consent"}
            or scope["method"] == "OPTIONS"
        ):
            return await app(scope, receive, send)
        if len(request.query_params) != len(request.query_params.multi_items()):
            return await reject()
        params = request.query_params
        if post:
            if (
                request.headers.get("content-type", "").split(";")[0]
                != "application/x-www-form-urlencoded"
            ):
                return await reject()
            body = bytearray()
            async for block in request.stream():
                if len(body) + len(block) > 16384:
                    return await reject()
                body.extend(block)
            try:
                pairs = parse_qsl(body.decode("utf8"), keep_blank_values=True, max_num_fields=32)
            except ValueError:
                return await reject()
            params = dict(pairs)
            if len(params) != len(pairs) or (path != "/consent" and request.query_params):
                return await reject()

            async def replay():
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            receive = replay

        if path in {"/authorize", "/token"}:
            if params.get("resource") != provider.resource:
                return await reject("invalid_target")
            if path == "/authorize" or params.get("grant_type") == "authorization_code":
                client = await provider.get_client(params.get("client_id", ""))
                if not client or params.get("redirect_uri") != str(client.redirect_uris[0]):
                    return await reject()
            if path == "/authorize" and params.get("code_challenge_method") != "S256":
                return await reject()
            if (
                path == "/token"
                and params.get("grant_type") == "authorization_code"
                and not re.fullmatch("[a-zA-Z0-9._~-]{43,128}", params.get("code_verifier", ""))
            ):
                return await reject()
        return await app(scope, receive, send)

    return guarded
