"""MCP OAuth provider for pre-registered clients, with an optional fixed HTTPS issuer."""

import os
import re
import secrets
import time
from dataclasses import dataclass
from html import escape
from urllib.parse import urlsplit

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse

from .permissions import Store, fingerprint, resolve, rules

SCOPE = "powerlit.read"
ACCESS_LIFETIME = 600
REFRESH_LIFETIME = 7 * 86400
NO_CACHE = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
}


def _random():
    return secrets.token_urlsafe(32)


def _error():
    return JSONResponse({"error": "access_denied"}, 403, headers=NO_CACHE)


@dataclass
class Intent:
    client: str
    params: AuthorizationParams
    expiry: int
    csrf: str = ""


class Provider:
    def __init__(self, store: Store, port: int, *, issuer: str | None = None):
        self.store = store
        # The externally visible issuer is supplied by the operator, never by forwarded headers.
        if issuer is not None and not re.fullmatch(
            r"https://[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?/[a-z0-9-]+", issuer
        ):
            raise ValueError("expected a fixed HTTPS issuer and one path segment")
        self.base = issuer or f"http://127.0.0.1:{port}"
        parsed = urlsplit(self.base)
        self.origin = f"{parsed.scheme}://{parsed.netloc}"
        self.resource = self.base + "/mcp"
        self.secure = issuer is not None
        self.cookie_path = parsed.path + "/consent"
        self.settings = AuthSettings(
            issuer_url=self.base,
            resource_server_url=self.resource,
            validate_token_resource=True,
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=False, valid_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )
        self.intents: dict[str, Intent] = {}
        with self.store.db() as db:
            clients = rules(db).clients
        secrets_in_use = set()
        for client in clients.values():
            value = os.getenv(client.secret_env, "")
            if not re.fullmatch("[A-Za-z0-9_-]{32,256}", value) or value in secrets_in_use:
                raise ValueError(f"set distinct random URL-safe credentials in {client.secret_env}")
            secrets_in_use.add(value)

    async def get_client(self, client_id):
        with self.store.db() as db:
            config = rules(db).clients.get(client_id)
        if config is None:
            return None
        value = os.getenv(config.secret_env, "")
        if not re.fullmatch("[A-Za-z0-9_-]{32,256}", value):
            return None
        return OAuthClientInformationFull(
            client_id=client_id,
            client_secret=value,
            redirect_uris=[config.redirect_uri],
            token_endpoint_auth_method="client_secret_post",
            scope=SCOPE,
        )

    async def authorize(self, client, params):
        if (
            params.resource != self.resource
            or params.scopes not in (None, [SCOPE])
            or not params.redirect_uri_provided_explicitly
            or not params.state
            or not re.fullmatch("[A-Za-z0-9_-]{43}", params.code_challenge)
        ):
            raise AuthorizeError("invalid_request", "invalid resource, state or challenge")
        now = int(time.time())
        self.intents = {k: v for k, v in self.intents.items() if v.expiry > now}
        if len(self.intents) >= 256:
            raise AuthorizeError("temporarily_unavailable")
        request_id = _random()
        self.intents[request_id] = Intent(client.client_id, params, now + 300)
        return self.base + "/consent?request_id=" + request_id

    async def consent(self, request: Request):
        key = request.query_params.get("request_id", "")
        intent = self.intents.get(key)
        if not intent or intent.expiry <= time.time():
            return _error()
        if request.method == "GET":
            intent.csrf = _random()
            page = f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
            <title>PowerLit 授权</title><h1>PowerLit 只读授权</h1>
            <p>请求连接的客户端为 <strong>{escape(intent.client)}</strong>。</p>
            <p>请核对管理员签发的登录码对应的用户、项目和可见材料。仅在本人主动连接时继续。</p>
            <form method="post" autocomplete="off">
            <input type="hidden" name="csrf" value="{intent.csrf}">
            <label>一次性登录码 <input type="password" name="login_code" required></label>
            <button name="decision" value="allow">同意只读访问</button>
            <button name="decision" value="deny" formnovalidate>拒绝</button></form></html>"""
            response = HTMLResponse(page, headers=NO_CACHE)
            response.set_cookie(
                "pl_" + key,
                intent.csrf,
                httponly=True,
                samesite="strict",
                max_age=300,
                path=self.cookie_path,
                secure=self.secure,
            )
            return response
        form = await request.form()
        expected = intent.csrf
        if (
            not expected
            or request.headers.get("origin") != self.origin
            or request.cookies.get("pl_" + key) != expected
            or form.get("csrf") != expected
        ):
            return _error()
        if self.intents.pop(key, None) is not intent:
            return _error()
        params = intent.params
        redirect = str(params.redirect_uri)
        client = await self.get_client(intent.client)
        if not client or redirect != str(client.redirect_uris[0]):
            return _error()
        if form.get("decision") != "allow":
            return self._redirect(params, error="access_denied")
        with self.store.db(write=True) as db:
            login = fingerprint(str(form.get("login_code", "")))
            row = db.execute(
                "SELECT * FROM logins WHERE key=? AND expiry>?", (login, time.time())
            ).fetchone()
            a = resolve(db, row["grant_name"]) if row else None
            if not a or a.client != intent.client:
                return _error()
            db.execute("DELETE FROM logins WHERE key=?", (login,))
            code = _random()
            db.execute(
                "INSERT INTO codes VALUES(?,?,?,?)",
                (fingerprint(code), a.name, int(time.time()) + 60, params.model_dump_json()),
            )
        return self._redirect(params, code=code)

    def _redirect(self, params, **result):
        url = construct_redirect_uri(
            str(params.redirect_uri),
            state=params.state,
            iss=str(self.settings.issuer_url),
            **result,
        )
        return RedirectResponse(
            url,
            status_code=303,
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    async def load_authorization_code(self, client, authorization_code):
        with self.store.db() as db:
            row = db.execute(
                "SELECT * FROM codes WHERE key=? AND expiry>?",
                (fingerprint(authorization_code), time.time()),
            ).fetchone()
            a = resolve(db, row["grant_name"]) if row else None
            if not a or a.client != client.client_id:
                return None
            p = AuthorizationParams.model_validate_json(row["body"])
            if p.resource != self.resource:
                return None
            return AuthorizationCode(
                code=authorization_code,
                scopes=[SCOPE],
                expires_at=row["expiry"],
                client_id=a.client,
                subject=a.subject,
                resource=self.resource,
                redirect_uri=p.redirect_uri,
                redirect_uri_provided_explicitly=True,
                code_challenge=p.code_challenge,
            )

    def _mint(self, db, a, *, family=None, deadline=None):
        now = int(time.time())
        if deadline is None:
            deadline = (
                min(now + REFRESH_LIFETIME, a.expires) if a.expires else now + REFRESH_LIFETIME
            )
        expires = min(now + ACCESS_LIFETIME, deadline)
        if expires <= now:
            raise TokenError("invalid_grant")
        access, refresh = _random(), _random()
        db.execute(
            "INSERT INTO sessions VALUES(?,?,?,?,?,?,?)",
            (
                family or _random(),
                a.name,
                self.resource,
                fingerprint(access),
                expires,
                fingerprint(refresh),
                deadline,
            ),
        )
        return OAuthToken(
            access_token=access, refresh_token=refresh, expires_in=expires - now, scope=SCOPE
        )

    async def exchange_authorization_code(self, client, authorization_code):
        with self.store.db(write=True) as db:
            row = db.execute(
                "DELETE FROM codes WHERE key=? AND expiry>? RETURNING grant_name",
                (fingerprint(authorization_code.code), time.time()),
            ).fetchone()
            a = resolve(db, row[0]) if row else None
            if not a or a.client != client.client_id:
                raise TokenError("invalid_grant")
            return self._mint(db, a)

    def _session(self, db, token, kind):
        row = db.execute(
            f"SELECT * FROM sessions WHERE {kind}_key=? AND {kind}_expiry>? AND resource=?",
            (fingerprint(token), time.time(), self.resource),
        ).fetchone()
        a = resolve(db, row["grant_name"]) if row else None
        return row, a

    def _replay(self, db, token, client):
        db.execute(
            "DELETE FROM sessions WHERE resource=? AND family IN "
            "(SELECT family FROM spent WHERE key=? AND client=?)",
            (self.resource, fingerprint(token), client),
        )

    async def load_refresh_token(self, client, refresh_token):
        with self.store.db(write=True) as db:
            row, a = self._session(db, refresh_token, "refresh")
            if not a:
                self._replay(db, refresh_token, client.client_id)
                return None
            if a.client != client.client_id:
                return None
            return RefreshToken(
                token=refresh_token,
                client_id=a.client,
                subject=a.subject,
                expires_at=row["refresh_expiry"],
                resource=self.resource,
                scopes=[SCOPE],
            )

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        with self.store.db(write=True) as db:
            row, a = self._session(db, refresh_token.token, "refresh")
            if not a:
                self._replay(db, refresh_token.token, client.client_id)
            elif a.client == client.client_id and scopes == [SCOPE]:
                db.execute(
                    "INSERT INTO spent VALUES(?,?,?,?)",
                    (row["refresh_key"], row["family"], a.client, row["refresh_expiry"]),
                )
                db.execute("DELETE FROM sessions WHERE family=?", (row["family"],))
                return self._mint(db, a, family=row["family"], deadline=row["refresh_expiry"])
        raise TokenError("invalid_grant")

    async def load_access_token(self, token):
        with self.store.db() as db:
            row, a = self._session(db, token, "access")
            if a:
                return AccessToken(
                    token=token,
                    client_id=a.client,
                    subject=a.subject,
                    resource=self.resource,
                    expires_at=row["access_expiry"],
                    scopes=[SCOPE],
                )
        return None

    async def revoke_token(self, token):
        with self.store.db(write=True) as db:
            key = fingerprint(token.token)
            db.execute(
                "DELETE FROM sessions WHERE resource=? AND (access_key=? OR refresh_key=?)",
                (self.resource, key, key),
            )

    def access(self):
        token = get_access_token()
        if token and token.resource == self.resource:
            with self.store.db() as db:
                _, access = self._session(db, token.token, "access")
                if access and access.client == token.client_id and access.subject == token.subject:
                    return access
        raise ValueError("authorization unavailable")
