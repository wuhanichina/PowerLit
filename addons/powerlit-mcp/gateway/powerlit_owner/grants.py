"""Owner grants and rotating opaque tokens. Independent local administrator and member identities."""

import json
import os
import re
import secrets
import sqlite3
import time
from base64 import urlsafe_b64encode
from contextlib import closing, contextmanager
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path

from . import settings as cfg

ORIGIN = cfg.ORIGIN
BASE = "/research/powerlit"
ISSUER = ORIGIN + BASE
RESOURCE = ISSUER + "/mcp"
GROK_ID = "powerlit-grok-bot"
GROK_RESOURCE = ISSUER + "/grok/mcp"
GROK_PRM = "/.well-known/oauth-protected-resource" + BASE + "/grok/mcp"
GROK_CALLBACKS = (
    "https://www.cursor.com/agents/mcp/oauth/callback",
    "https://www.cursor.com/bot/mcp/oauth/callback",
    "http://localhost:8787/callback",
    "http://127.0.0.1:8787/callback",
)
PRM = "/.well-known/oauth-protected-resource" + BASE + "/mcp"
ASM = "/.well-known/oauth-authorization-server" + BASE
READ = "powerlit:read"
SCOPES = [READ, "offline_access"]
# Pre-provisioned desktop clients have no redirect URI, public registration, or code flow.
DEVICES = {"claude": "powerlit-claude-device", "gemini": "powerlit-gemini-device"}
DEVICE_RESOURCES = {cid: ISSUER + "/" + name + "/mcp" for name, cid in DEVICES.items()}
DEVICE_LABELS = {DEVICES["claude"]: "Claude Code", DEVICES["gemini"]: "Gemini"}
# Official metadata, pinned to the one supported host. Never fetch a client-provided URL.
CIMD = "https://chatgpt.com/oauth/client.json"
CALLBACK = "https://chatgpt.com/connector_platform_oauth_redirect"
ACCESS_SECONDS = 3600
IDLE_SECONDS = 180 * 86400
READER_COOKIE = "__Host-PowerLitReader"
HUB_COOKIE = "__Host-PowerLitOwner"
BIND_COOKIE = "__Secure-PowerLitConsent"

DDL = """
CREATE TABLE IF NOT EXISTS clients (
 id TEXT PRIMARY KEY, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS consent (
 key TEXT PRIMARY KEY, client TEXT NOT NULL, state TEXT NOT NULL,
 challenge TEXT NOT NULL, scope TEXT NOT NULL, expires INTEGER NOT NULL,
 code TEXT UNIQUE, owner TEXT
);
CREATE TABLE IF NOT EXISTS grok_clients (
 client TEXT PRIMARY KEY REFERENCES clients(id) ON DELETE CASCADE, callbacks TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS redirects (
 key TEXT PRIMARY KEY REFERENCES consent(key) ON DELETE CASCADE, uri TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS grants (
 id TEXT PRIMARY KEY, client TEXT NOT NULL, owner TEXT NOT NULL,
 resource TEXT NOT NULL, scope TEXT NOT NULL, issued INTEGER NOT NULL,
 deadline INTEGER NOT NULL, revoked INTEGER, last_used INTEGER,
 calls INTEGER NOT NULL DEFAULT 0, rotations INTEGER NOT NULL DEFAULT 0, last_rotated INTEGER,
 initial_lifetime INTEGER NOT NULL DEFAULT 3600
);
CREATE TABLE IF NOT EXISTS tokens (
 digest TEXT PRIMARY KEY, kind TEXT NOT NULL, grant_id TEXT NOT NULL REFERENCES grants(id),
 expires INTEGER NOT NULL, spent INTEGER
);
CREATE TABLE IF NOT EXISTS connection_labels(id TEXT PRIMARY KEY,label TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_grant ON tokens(grant_id);
CREATE INDEX IF NOT EXISTS by_expiry ON tokens(expires);
"""


def now():
    return int(time.time())


def secret(kind):
    return kind + "_" + secrets.token_urlsafe(32)


def digest(value):
    return sha256(value.encode()).hexdigest()


def pkce(verifier):
    return urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")


class Problem(Exception):
    def __init__(self, message="invalid_request", status=400):
        super().__init__(message)
        self.status = status


def require(ok, message="invalid_request", status=400):
    if not ok:
        raise Problem(message, status)


def scope(value):
    require(isinstance(value, str) and len(value) < 128, "invalid_scope")
    items = set(value.split())
    require(READ in items and items <= set(SCOPES), "invalid_scope")
    return " ".join(x for x in SCOPES if x in items)


def owner(hub, *, cookie="", subject=""):
    """Use the same session digest and immutable user ID as the existing M14 callback."""
    with closing(
        sqlite3.connect(Path(hub).resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        if subject:
            row = db.execute(
                "SELECT id FROM users WHERE id=? AND login='owner' AND enabled=1", (subject,)
            ).fetchone()
        else:
            row = (
                db.execute(
                    """SELECT u.id FROM users u JOIN sessions s ON s.who=u.id
                      WHERE u.enabled=1 AND u.login='owner' AND s.hash=? AND s.expires>?""",
                    (digest(cookie), now()),
                ).fetchone()
                if cookie
                else None
            )
    if not row:
        raise Problem("owner_required", 403)
    return row[0]


def reader(hub, *, cookie="", subject=""):
    from .member import lookup

    return lookup(hub, cookie=cookie, subject=subject)


def require_principal(hub, subject, resource):
    try:
        return owner(hub, subject=subject)
    except Problem:
        require(
            subject and resource == RESOURCE and reader(hub, subject=subject),
            "reader_required",
            403,
        )
        return subject


@contextmanager
def connect(file, write=False):
    with closing(sqlite3.connect(file, timeout=6)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def init(file):
    with connect(file) as db:
        db.executescript(DDL)


def cleanup(db):
    db.execute("DELETE FROM consent WHERE expires<=?", (now(),))
    db.execute("DELETE FROM tokens WHERE expires<=?", (now(),))


def grok(cid):
    return cid == GROK_ID or cid.startswith("plgrok_")


def audience(cid):
    if cid in DEVICE_RESOURCES:
        return DEVICE_RESOURCES[cid]
    return GROK_RESOURCE if grok(cid) else RESOURCE


def label(cid):
    if cid in DEVICE_LABELS:
        return DEVICE_LABELS[cid]
    return "Grok Bot" if grok(cid) else "ChatGPT"


def client(db, cid):
    if cid not in (CIMD, GROK_ID):
        require(db.execute("SELECT 1 FROM clients WHERE id=?", (cid,)).fetchone(), "invalid_client")


def register(file, data):
    require(
        data.get("client_id") not in DEVICES.values()
        and data.get("resource") not in DEVICE_RESOURCES.values(),
        "invalid_client",
    )
    uris = data.get("redirect_uris")
    other = uris != [CALLBACK]
    if other:
        known = GROK_CALLBACKS + ("cursor://anysphere.cursor-mcp/oauth/callback",)
        require(
            isinstance(uris, list)
            and 1 <= len(uris) <= len(known)
            and all(u in known for u in uris)
            and any(u in GROK_CALLBACKS for u in uris),
            "invalid_redirect_uri",
        )
    require(data.get("token_endpoint_auth_method", "none") == "none", "invalid_client_metadata")
    require(data.get("response_types", ["code"]) == ["code"], "invalid_client_metadata")
    kinds = data.get("grant_types", ["authorization_code", "refresh_token"])
    require(
        isinstance(kinds, list)
        and "authorization_code" in kinds
        and all(x in ("authorization_code", "refresh_token") for x in kinds),
        "invalid_client_metadata",
    )
    if "scope" in data:
        scope(data["scope"])
    cid, stamp = secret("plgrok" if other else "plclient"), now()
    with connect(file, True) as db:
        # Keep registered IDs that are in use. Limit growth from abandoned setup attempts.
        db.execute(
            """DELETE FROM clients WHERE created<? AND id NOT IN (SELECT client FROM grants)
                      AND id NOT IN (SELECT client FROM consent)""",
            (stamp - 90 * 86400,),
        )
        require(
            db.execute("SELECT count(*) FROM clients WHERE created>?", (stamp - 3600,)).fetchone()[
                0
            ]
            < 120,
            "temporarily_unavailable",
            429,
        )
        db.execute("INSERT INTO clients VALUES(?,?)", (cid, stamp))
        if other:
            db.execute("INSERT INTO grok_clients VALUES(?,?)", (cid, json.dumps(uris)))
    return {
        "client_id": cid,
        "client_id_issued_at": stamp,
        "client_name": label(cid),
        "token_endpoint_auth_method": "none",
        "redirect_uris": uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": " ".join(SCOPES),
    }


def begin(file, q):
    cid = q.get("client_id", "")
    require(cid not in DEVICE_RESOURCES, "invalid_client")
    uri = q.get("redirect_uri", "")
    require(q.get("response_type") == "code")
    require(uri in (GROK_CALLBACKS if grok(cid) else (CALLBACK,)), "invalid_redirect_uri")
    require(
        q.get("resource", GROK_RESOURCE if grok(cid) else "") == audience(cid), "invalid_target"
    )
    require(
        q.get("code_challenge_method") == "S256"
        and re.fullmatch(r"[A-Za-z0-9_-]{43}", q.get("code_challenge", ""))
    )
    state = q.get("state", "")
    require(0 < len(state) <= 3072 and state.isprintable())
    requested = scope(q.get("scope", " ".join(SCOPES)))
    handle, binding = secret("plflow"), secret("plbind")
    with connect(file, True) as db:
        client(db, cid)
        if grok(cid) and cid != GROK_ID:
            row = db.execute("SELECT callbacks FROM grok_clients WHERE client=?", (cid,)).fetchone()
            require(row and uri in json.loads(row["callbacks"]), "invalid_redirect_uri")
        cleanup(db)
        require(
            db.execute("SELECT count(*) FROM consent").fetchone()[0] < 500,
            "temporarily_unavailable",
            429,
        )
        db.execute(
            """INSERT INTO consent(key,client,state,challenge,scope,expires)
                      VALUES (?,?,?,?,?,?)""",
            (
                digest(handle + binding),
                q["client_id"],
                state,
                q["code_challenge"],
                requested,
                now() + 600,
            ),
        )
        db.execute("INSERT INTO redirects VALUES(?,?)", (digest(handle + binding), uri))
    return handle, binding


def consent(file, who, binding, handle, choice, *, trusted=False):
    require(
        isinstance(handle, str) and binding and re.fullmatch(r"plflow_[\w-]{43}", handle),
        "request_expired",
        410,
    )
    with connect(file, True) as db:
        key = digest(handle + binding)
        row = db.execute(
            "SELECT * FROM consent WHERE key=? AND expires>? AND code IS NULL", (key, now())
        ).fetchone()
        require(row, "request_expired", 410)
        require(not trusted or audience(row["client"]) == RESOURCE, "reader_client_denied", 403)
        if choice == "review":
            db.execute("UPDATE consent SET owner=? WHERE key=?", (who, key))
            return {"expires": row["expires"], "client": label(row["client"])}
        require(choice == "deny" or row["owner"] == who, "review_required", 403)
        redirect = db.execute("SELECT uri FROM redirects WHERE key=?", (key,)).fetchone()
        resp = {
            "iss": ISSUER,
            "state": row["state"],
            "destination": redirect["uri"] if redirect else CALLBACK,
        }
        if choice == "deny":
            resp["error"] = "access_denied"
            db.execute("DELETE FROM consent WHERE key=?", (key,))
        else:
            require(choice == "approve")
            resp["code"] = secret("plcode")
            db.execute(
                "UPDATE consent SET owner=?,code=?,expires=? WHERE key=?",
                (who, digest(resp["code"]), now() + 90, key),
            )
        return resp


def issue(db, gid, granted, stamp, lifetime=ACCESS_SECONDS):
    resource = db.execute("SELECT resource FROM grants WHERE id=?", (gid,)).fetchone()[0]
    access, refresh = secret("placcess"), secret("plrefresh")
    db.executemany(
        "INSERT INTO tokens(digest,kind,grant_id,expires) VALUES (?,?,?,?)",
        [
            (digest(access), "access", gid, stamp + lifetime),
            (digest(refresh), "refresh", gid, stamp + IDLE_SECONDS),
        ],
    )
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "Bearer",
        "expires_in": lifetime,
        "scope": granted,
        "resource": resource,
    }


def exchange(file, hub, q):
    kind, cid = q.get("grant_type"), q.get("client_id", "")
    require(kind in ("authorization_code", "refresh_token"), "unsupported_grant_type")
    resource = audience(cid)
    device = cid in DEVICE_RESOURCES
    if device:
        required = {"client_id", "resource", "grant_type", "refresh_token"}
        require(kind == "refresh_token", "unsupported_grant_type")
        require(required <= set(q) <= required | {"scope"})
        require(re.fullmatch(r"plrefresh_[A-Za-z0-9_-]{43}", q["refresh_token"]), "invalid_grant")
    require(
        q.get("resource", resource if kind == "refresh_token" or grok(cid) else "") == resource,
        "invalid_target",
    )
    require(
        not any(k in q for k in ("client_secret", "client_assertion", "client_assertion_type")),
        "invalid_client",
    )
    with connect(file, True) as db:
        if not device:
            client(db, cid)
        stamp = now()
        cleanup(db)
        if kind == "authorization_code":
            verifier = q.get("code_verifier", "")
            require(re.fullmatch(r"[A-Za-z0-9_.~-]{43,128}", verifier), "invalid_grant")
            row = db.execute(
                "SELECT * FROM consent WHERE code=? AND client=? AND expires>?",
                (digest(q.get("code", "")), cid, stamp),
            ).fetchone()
            require(row and compare_digest(row["challenge"], pkce(verifier)), "invalid_grant")
            uri = db.execute("SELECT uri FROM redirects WHERE key=?", (row["key"],)).fetchone()
            require(q.get("redirect_uri") == (uri["uri"] if uri else CALLBACK), "invalid_grant")
            require_principal(hub, row["owner"], resource)
            db.execute("DELETE FROM consent WHERE key=?", (row["key"],))
            gid = secret("link")
            # Optional commissioning check. Only the first grant in a new store, never a refresh.
            short = (
                os.environ.get("POWERLIT_VERIFY_FIRST_REFRESH") == "1"
                and not db.execute("SELECT 1 FROM grants LIMIT 1").fetchone()
            )
            lifetime = 180 if short else ACCESS_SECONDS
            db.execute(
                """INSERT INTO grants(id,client,owner,resource,scope,issued,deadline,initial_lifetime)
                    VALUES(?,?,?,?,?,?,?,?)""",
                (
                    gid,
                    cid,
                    row["owner"],
                    resource,
                    row["scope"],
                    stamp,
                    stamp + IDLE_SECONDS,
                    lifetime,
                ),
            )
            return issue(db, gid, row["scope"], stamp, lifetime)
        row = db.execute(
            """SELECT g.*,t.spent FROM tokens t JOIN grants g ON t.grant_id=g.id
                         WHERE t.digest=? AND t.kind='refresh' AND g.client=? AND g.resource=?
                         AND t.expires>? AND g.revoked IS NULL AND g.deadline>?""",
            (digest(q.get("refresh_token", "")), cid, resource, stamp, stamp),
        ).fetchone()
        require(row, "invalid_grant")
        if device:
            require(row["scope"] == " ".join(SCOPES), "invalid_scope")
        if "scope" in q:
            require(scope(q["scope"]) == row["scope"], "invalid_scope")
        require_principal(hub, row["owner"], resource)
        if row["spent"] is not None:
            # Commit the family revocation before returning an invalid-grant response.
            db.execute("UPDATE grants SET revoked=? WHERE id=?", (stamp, row["id"]))
        else:
            db.execute(
                "UPDATE tokens SET spent=? WHERE digest=?", (stamp, digest(q["refresh_token"]))
            )
            db.execute(
                "UPDATE grants SET deadline=?,rotations=rotations+1,last_rotated=? WHERE id=?",
                (stamp + IDLE_SECONDS, stamp, row["id"]),
            )
            result = issue(db, row["id"], row["scope"], stamp)
            if device:
                require(result["resource"] == resource, "invalid_target")
                owner(hub, subject=row["owner"])
            return result
    raise Problem("invalid_grant")


def access(file, hub, raw, resource=RESOURCE):
    require(re.fullmatch(r"placcess_[A-Za-z0-9_-]{43}", raw), "invalid_token", 401)
    with connect(file) as db:
        row = db.execute(
            """SELECT g.* FROM grants g JOIN tokens t ON t.grant_id=g.id
                    WHERE t.digest=? AND t.kind='access' AND t.expires>? AND g.deadline>?
                    AND g.revoked IS NULL AND g.resource=?""",
            (digest(raw), now(), now(), resource),
        ).fetchone()
    require(
        row and READ in row["scope"].split() and audience(row["client"]) == resource,
        "invalid_token",
        401,
    )
    try:
        require_principal(hub, row["owner"], resource)
    except Problem:
        raise Problem("invalid_token", 401) from None
    return row


def revoke(file, q):
    cid = q.get("client_id", "")
    resource = audience(cid)
    with connect(file, True) as db:
        if cid in DEVICE_RESOURCES:
            require(q.get("resource", resource) == resource, "invalid_target")
        else:
            client(db, cid)
        db.execute(
            """UPDATE grants SET revoked=? WHERE client=? AND resource=? AND revoked IS NULL
                   AND id IN (SELECT grant_id FROM tokens WHERE digest=?)""",
            (now(), cid, resource, digest(q.get("token", ""))),
        )


def manage(file, who, revoke_id=None):
    with connect(file, revoke_id is not None) as db:
        if revoke_id is not None:
            require(isinstance(revoke_id, str) and revoke_id)
            require(
                db.execute(
                    "SELECT 1 FROM grants WHERE owner=? AND id=?", (who, revoke_id)
                ).fetchone(),
                "connection_not_found",
                404,
            )
            db.execute(
                "UPDATE grants SET revoked=? WHERE owner=? AND id=? AND revoked IS NULL",
                (now(), who, revoke_id),
            )
        rows = db.execute(
            """SELECT id,issued,deadline,last_used,calls,rotations,last_rotated,client
                              FROM grants WHERE owner=? AND revoked IS NULL AND deadline>?
                              ORDER BY issued DESC""",
            (who, now()),
        )
        links = [dict(row) for row in rows]
        for item in links:
            named = db.execute(
                "SELECT label FROM connection_labels WHERE id=?", (item["id"],)
            ).fetchone()
            if named:
                item["label"] = named[0]
        for link in links:
            link["app"] = label(link.pop("client"))
        return links
