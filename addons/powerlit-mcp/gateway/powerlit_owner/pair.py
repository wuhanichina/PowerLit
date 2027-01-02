import re
import secrets
import sqlite3
import sys
from contextlib import closing

from . import grants as g
from . import settings as cfg

DB = cfg.STATE / "principals.db"
COOKIE = "__Host-PowerLitPair"


def approve(dbpath, code):
    if not re.fullmatch("[0-9A-F]{12}", code):
        return False
    with closing(sqlite3.connect(dbpath)) as db, db:
        return (
            db.execute(
                "UPDATE pair SET approved=1 WHERE code=? AND expires>? AND approved=0",
                (g.digest(code), g.now()),
            ).rowcount
            == 1
        )


def action(dbpath, mode):
    from flask import jsonify, request

    now = g.now()
    with closing(sqlite3.connect(dbpath)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM pair WHERE expires<=?", (now,))
        db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        if mode == "logout":
            db.execute(
                "DELETE FROM sessions WHERE hash=?",
                (g.digest(request.cookies.get(g.HUB_COOKIE, "")),),
            )
            r = jsonify(ok=True)
            r.delete_cookie(g.HUB_COOKIE, secure=True, path="/")
            return r
        if mode == "start":
            g.require(db.execute("SELECT count(*) FROM pair").fetchone()[0] < 100, "busy", 429)
            code = secrets.token_hex(6).upper()
            bind = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO pair(code,binding,expires) VALUES(?,?,?)",
                (g.digest(code), g.digest(bind), now + 300),
            )
            r = jsonify(code=code)
            r.set_cookie(
                COOKIE, bind, secure=True, httponly=True, samesite="Strict", path="/", max_age=300
            )
            return r
        g.require(mode == "finish")
        v = g.digest(request.cookies.get(COOKIE, ""))
        row = db.execute("SELECT approved FROM pair WHERE binding=?", (v,)).fetchone()
        g.require(row, "request_expired", 410)
        if not row[0]:
            return jsonify(ok=False)
        db.execute("DELETE FROM pair WHERE binding=?", (v,))
        sid = secrets.token_urlsafe(32)
        who = db.execute("SELECT id FROM users WHERE login='owner' AND enabled=1").fetchone()[0]
        db.execute("INSERT INTO sessions VALUES(?,?,?)", (g.digest(sid), who, now + 86400 * 7))
        r = jsonify(ok=True)
        r.delete_cookie(COOKIE, secure=True, path="/")
        r.set_cookie(
            g.HUB_COOKIE,
            sid,
            secure=True,
            httponly=True,
            samesite="Lax",
            path="/",
            max_age=86400 * 7,
        )
        return r


if __name__ == "__main__":
    if not approve(DB, sys.stdin.readline(32).strip().upper()):
        sys.exit("Expired or invalid")
    print("Approved")
