import re
import secrets
import string
import threading

from flask import jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from . import grants as g


def init(path):
    with g.connect(path) as db:
        db.executescript("""
    CREATE TABLE IF NOT EXISTS members(id TEXT PRIMARY KEY,login TEXT NOT NULL UNIQUE,name TEXT NOT NULL,credential TEXT,status TEXT NOT NULL,code TEXT UNIQUE,created INTEGER,changed INTEGER,attempts INTEGER);
    CREATE TABLE IF NOT EXISTS logins(hash TEXT PRIMARY KEY,subject TEXT,expires INTEGER);
    CREATE TABLE IF NOT EXISTS events(subject TEXT,action TEXT,at INTEGER);
    """)


pool = threading.BoundedSemaphore(2)


def letters(db):
    for _ in range(30):
        code = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
        if not db.execute("select 1 from members where code=?", (code,)).fetchone():
            return code
    raise g.Problem("busy", 429)


def lookup(path, subject="", cookie=""):
    if not subject and not cookie:
        return None
    with g.connect(path) as db:
        q = "SELECT id FROM members WHERE status='active' AND "
        row = (
            db.execute(q + "id=?", (subject,)).fetchone()
            if subject
            else db.execute(
                q + "id IN (SELECT subject FROM logins WHERE hash=? AND expires>?)",
                (g.digest(cookie), g.now()),
            ).fetchone()
        )
        return (row[0], None) if row else None


def logout(path):
    with g.connect(path, True) as db:
        db.execute(
            "DELETE FROM logins WHERE hash=? OR expires<=?",
            (g.digest(request.cookies.get(g.READER_COOKIE, "")), g.now()),
        )


def identify(path, data):
    new = data["action"] == "register"
    login, pw, name = data.get("login"), data.get("password"), data.get("name")
    g.require(isinstance(login, str) and re.fullmatch("[a-zA-Z0-9._-]{4,48}", login))
    login = login.lower()
    g.require(
        login not in ("owner", "root", "admin", "powerlit", "administrator"), "unavailable_login"
    )
    g.require(isinstance(pw, str) and 10 <= len(pw) <= 128 and pw.strip())
    if new:
        g.require(isinstance(name, str) and name.isprintable() and 1 <= len(name.strip()) <= 36)
    g.require(pool.acquire(False), "busy", 429)
    try:
        if new:
            hashed = generate_password_hash(pw, method="scrypt:32768:8:1")
        else:
            with g.connect(path) as db:
                user = db.execute(
                    "SELECT id,credential FROM members WHERE login=?", (login,)
                ).fetchone()
            g.require(user and user[1] and check_password_hash(user[1], pw), "invalid_login", 403)
    finally:
        pool.release()
    with g.connect(path, True) as db:
        now = g.now()
        if new:
            g.require(
                not db.execute("SELECT 1 FROM members WHERE login=?", (login,)).fetchone(),
                "unavailable_login",
                409,
            )
            g.require(
                db.execute("SELECT count(*) FROM members WHERE status='pending'").fetchone()[0]
                < 2000,
                "busy",
                429,
            )
            uid = "u_" + secrets.token_hex(16)
            db.execute(
                "INSERT INTO members VALUES(?,?,?,?,'pending',?,?,?,0)",
                (uid, login, name.strip(), hashed, letters(db), now, now),
            )
        else:
            uid = user[0]
        m = db.execute("SELECT * FROM members WHERE id=?", (uid,)).fetchone()
        g.require(m and m["status"] in ("pending", "active"), "not_active", 403)
        if m["status"] == "pending":
            code = m["code"]
            if now >= m["changed"] + 86400 or m["attempts"] >= 5:
                code = letters(db)
                db.execute(
                    "UPDATE members SET code=?,changed=?,attempts=0 WHERE id=?", (code, now, uid)
                )
            return jsonify(pending=True, name=m["name"], login=login, code=code)
        sid = secrets.token_urlsafe(32)
        db.execute(
            "DELETE FROM logins WHERE expires<=? OR hash=?",
            (now, g.digest(request.cookies.get(g.READER_COOKIE, ""))),
        )
        db.execute("INSERT INTO logins VALUES(?,?,?)", (g.digest(sid), uid, now + 604800))
        r = jsonify(ok=True)
        r.delete_cookie(g.HUB_COOKIE, path="/", secure=True)
        r.set_cookie(
            g.READER_COOKIE,
            sid,
            secure=True,
            httponly=True,
            samesite="Lax",
            path="/",
            max_age=604800,
        )
        return r


def manage(path, file, data):
    op = data["action"]
    g.owner(path, cookie=request.cookies.get(g.HUB_COOKIE, ""))
    bad = False
    with g.connect(path, True) as db:
        if op != "members":
            uid = data.get("id")
            g.require(
                isinstance(uid, str)
                and re.fullmatch(r"u_[a-f0-9]{32}", uid)
                and data.get("confirm") is True
            )
            m = db.execute("SELECT * FROM members WHERE id=?", (uid,)).fetchone()
            g.require(
                m and m["status"] == ("active" if op == "withdraw" else "pending"),
                "not_active",
                409,
            )
            if op == "accept":
                code = data.get("code")
                bad = not (
                    isinstance(code, str)
                    and re.fullmatch("[a-zA-Z]{4}", code)
                    and g.now() < m["changed"] + 86400
                    and m["attempts"] < 5
                    and secrets.compare_digest(m["code"], code.upper())
                )
            if bad:
                db.execute("UPDATE members SET attempts=attempts+1 WHERE id=?", (uid,))
            else:
                status = {"withdraw": "revoked", "accept": "active", "reject": "rejected"}[op]
                db.execute(
                    "UPDATE members SET status=?,changed=?,code=NULL,credential=CASE WHEN ?='active' THEN credential ELSE NULL END WHERE id=?",
                    (status, g.now(), status, uid),
                )
                db.execute("DELETE FROM logins WHERE subject=?", (uid,))
                if op == "withdraw":
                    # Both local SQLite files use rollback journals. Commit together.
                    db.execute("ATTACH DATABASE ? AS oauth", (str(file),))
                    for schema in ("main", "oauth"):
                        g.require(
                            db.execute("PRAGMA " + schema + ".journal_mode").fetchone()[0]
                            == "delete",
                            "busy",
                            503,
                        )
                    db.execute(
                        "UPDATE oauth.grants SET revoked=? WHERE owner=? AND revoked IS NULL",
                        (g.now(), uid),
                    )
                    db.execute("DELETE FROM oauth.consent WHERE owner=?", (uid,))
                db.execute("INSERT INTO events VALUES(?,?,?)", (uid, op, g.now()))
        rows = [
            dict(x)
            for x in db.execute(
                "SELECT id,name,login,status,created FROM members ORDER BY status='pending' DESC,created DESC"
            )
        ]
    g.require(not bad, "bad_code")
    return jsonify(members=rows)
