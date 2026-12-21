"""Local operator policy. A connection never accepts identity or project from tool arguments."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .source import canonical, digest, normalize_doi

Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_.-]{1,80}$")]
Kind = Literal["original", "analysis", "writing"]
Kinds = Annotated[frozenset[Kind], Field(min_length=1)]
LOGIN_SECONDS = 300
SCHEMA = """
CREATE TABLE rules(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL);
CREATE TABLE grants(name TEXT PRIMARY KEY,policy_hash TEXT NOT NULL,enabled INTEGER NOT NULL);
CREATE TABLE logins(key TEXT PRIMARY KEY,grant_name TEXT,expiry INTEGER);
CREATE TABLE codes(key TEXT PRIMARY KEY,grant_name TEXT,expiry INTEGER,body TEXT);
CREATE TABLE sessions(family TEXT PRIMARY KEY,grant_name TEXT,resource TEXT,
    access_key TEXT UNIQUE,access_expiry INTEGER,refresh_key TEXT UNIQUE,refresh_expiry INTEGER);
CREATE TABLE spent(key TEXT PRIMARY KEY,family TEXT,client TEXT,expiry INTEGER);
PRAGMA user_version=1;
PRAGMA application_id=1347177777;
"""


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Client(Strict):
    redirect_uri: Annotated[
        str, Field(pattern=r"^http://127\.0\.0\.1:[1-9][0-9]{0,4}/[a-zA-Z0-9/_-]+$")
    ]
    secret_env: Annotated[str, Field(pattern=r"^POWERLIT_OAUTH_[A-Z0-9_]+$")]

    @model_validator(mode="after")
    def valid_redirect(self):
        from urllib.parse import urlsplit

        if not urlsplit(self.redirect_uri).port:
            raise ValueError("invalid redirect port")
        return self


class Member(Strict):
    kinds: Kinds
    expires: int | None = None


class Project(Strict):
    papers: dict[str, Kinds]
    members: dict[Name, Member]


class Connection(Member):
    subject: Name
    project: Name
    client: Name


def paper_key(value):
    if re.fullmatch("[a-f0-9]{64}", value):
        return value
    doi = normalize_doi(value)
    if not re.fullmatch(r"10\.\d{4,9}/\S+", doi):
        raise ValueError("expected DOI or full paper_id")
    return digest(("doi:" + doi).encode())


@dataclass(frozen=True)
class Access:
    name: str
    subject: str
    client: str
    project: str
    kinds: frozenset
    allowed: dict
    expires: int | None

    def ids(self, kind):
        if kind not in self.kinds:
            raise ValueError("material not available")
        return json.dumps(self.allowed.get(kind, []))


class Policy(Strict):
    clients: dict[Name, Client]
    projects: dict[Name, Project]
    connections: dict[Name, Connection]

    @model_validator(mode="after")
    def consistent(self):
        if len({c.secret_env for c in self.clients.values()}) != len(self.clients):
            raise ValueError("use a distinct secret variable per client")
        for p in self.projects.values():
            if len({paper_key(x) for x in p.papers}) != len(p.papers):
                raise ValueError("duplicate paper identity")
        for x in self.connections.values():
            if (
                x.client not in self.clients
                or x.project not in self.projects
                or x.subject not in self.projects[x.project].members
            ):
                raise ValueError("unregistered client, project or member")
        return self

    def access(self, name):
        conn = self.connections[name]
        project = self.projects[conn.project]
        member = project.members[conn.subject]
        kinds = conn.kinds & member.kinds
        allowed = {k: [] for k in kinds}
        for key, permitted in project.papers.items():
            pid = paper_key(key)
            for kind in kinds & permitted:
                allowed[kind].append(pid)
        expires = min((t for t in (conn.expires, member.expires) if t is not None), default=None)
        return Access(name, conn.subject, conn.client, conn.project, kinds, allowed, expires)

    def revision(self, name):
        a = self.access(name)
        return digest(
            canonical(
                [
                    a.subject,
                    a.project,
                    a.client,
                    self.clients[a.client].model_dump(),
                    sorted(a.kinds),
                    {k: sorted(v) for k, v in a.allowed.items()},
                    a.expires,
                ]
            )
        )


def fingerprint(value):
    return digest(value.encode())


def _clear(c, name):
    for table in ("sessions", "logins", "codes"):
        c.execute(f"DELETE FROM {table} WHERE grant_name=?", (name,))


def rules(c):
    return Policy.model_validate_json(
        c.execute("SELECT payload FROM rules WHERE id=1").fetchone()[0]
    )


def resolve(c, name):
    row = c.execute("SELECT enabled FROM grants WHERE name=?", (name,)).fetchone()
    if not row or not row[0]:
        return None
    a = rules(c).access(name)
    if (a.expires is not None and a.expires <= time.time()) or not any(a.allowed.values()):
        return None
    return a


class Store:
    def __init__(self, path: Path):
        if not path:
            raise ValueError("configure access_db before using the OAuth service")
        self.path = path

    @contextmanager
    def db(self, *, write=False, init=False):
        if init:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        mode = "rwc" if init else "rw" if write else "ro"
        with (
            closing(
                sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=3)
            ) as c,
            c,
        ):
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA trusted_schema=OFF")
            if init and not c.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                c.executescript(SCHEMA)
            if (
                c.execute("PRAGMA application_id").fetchone()[0] != 1347177777
                or c.execute("PRAGMA user_version").fetchone()[0] != 1
            ):
                raise ValueError("not a PowerLit access database")
            c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            if write:
                now = int(time.time())
                for table in ("logins", "codes", "spent"):
                    c.execute(f"DELETE FROM {table} WHERE expiry<=?", (now,))
                c.execute("DELETE FROM sessions WHERE refresh_expiry<=?", (now,))
            yield c

    def apply(self, policy: Policy):
        with self.db(init=True, write=True) as c:
            old = {r["name"]: r["policy_hash"] for r in c.execute("SELECT * FROM grants")}
            changed = []
            for name in sorted(set(old) | set(policy.connections)):
                new = policy.revision(name) if name in policy.connections else None
                if old.get(name) == new:
                    continue
                changed.append(name)
                _clear(c, name)
                if new:
                    # Updating a project must not implicitly re-enable a revoked connection.
                    c.execute(
                        "INSERT INTO grants VALUES(?,?,1) ON CONFLICT(name) DO UPDATE SET "
                        "policy_hash=excluded.policy_hash",
                        (name, new),
                    )
                else:
                    c.execute("DELETE FROM grants WHERE name=?", (name,))
            c.execute("INSERT OR REPLACE INTO rules VALUES(1,?)", (policy.model_dump_json(),))
        return {"connections": len(policy.connections), "changed": changed}

    def issue(self, name):
        with self.db(write=True) as c:
            a = resolve(c, name)
            if not a:
                raise ValueError("connection not available")
            code = secrets.token_urlsafe(32)
            c.execute("DELETE FROM logins WHERE grant_name=?", (name,))
            c.execute(
                "INSERT INTO logins VALUES(?,?,?)",
                (fingerprint(code), name, int(time.time()) + LOGIN_SECONDS),
            )
            return {
                "connection": name,
                "subject": a.subject,
                "client": a.client,
                "project": a.project,
                "kinds": sorted(a.kinds),
                "valid_seconds": LOGIN_SECONDS,
                "login_code": code,
            }

    def enable(self, name, enabled):
        with self.db(write=True) as c:
            if not c.execute("UPDATE grants SET enabled=? WHERE name=?", (enabled, name)).rowcount:
                raise ValueError("unknown connection")
            if not enabled:
                _clear(c, name)
        return {"connection": name, "enabled": enabled}

    def listing(self):
        with self.db() as c:
            p = rules(c)
            return [
                {
                    "connection": k,
                    "subject": v.subject,
                    "project": v.project,
                    "client": v.client,
                    "kinds": sorted(p.access(k).kinds),
                    "active": bool(resolve(c, k)),
                    "sessions": c.execute(
                        "SELECT count(*) FROM sessions WHERE grant_name=? AND refresh_expiry>?",
                        (k, time.time()),
                    ).fetchone()[0],
                }
                for k, v in p.connections.items()
            ]
