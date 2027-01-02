"""Start the gateway as an unprivileged Linux account."""

import argparse
import logging
import os
import secrets
import sqlite3
from contextlib import closing

from . import grants, member
from . import settings as cfg


def initialize(base):
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    dbpath = base / "principals.db"
    with closing(sqlite3.connect(dbpath)) as db, db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, login TEXT UNIQUE, enabled INTEGER);
        CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,who TEXT,expires INTEGER);
        CREATE TABLE IF NOT EXISTS pair(code TEXT PRIMARY KEY,binding TEXT UNIQUE,expires INTEGER,approved INTEGER DEFAULT 0);
        """)
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM users WHERE login='owner'").fetchone():
            if cfg.EXTERNAL_OWNER:
                raise ValueError("Provision the existing administrator identity first")
            db.execute("INSERT INTO users VALUES(?, 'owner',1)", ("u_" + secrets.token_hex(16),))
    member.init(dbpath)
    grants.init(base / "links.db")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--init", action="store_true")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()
    os.umask(0o077)
    if args.init:
        initialize(cfg.STATE)
        return
    if cfg.HOST.endswith(".invalid") or not (cfg.STATE / "principals.db").is_file():
        parser.error("Configure POWERLIT_ORIGIN and run --init first")
    from waitress import serve

    from . import authority, gateway

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("waitress").setLevel(logging.ERROR)
    db = cfg.STATE / "principals.db"
    app = gateway.app_for(cfg.STATE / "links.db", db, gateway.unix_channel)
    authority.start(db)
    serve(
        app,
        host="127.0.0.1",
        port=args.port,
        threads=5,
        max_request_body_size=32768,
        channel_timeout=45,
        ident="PowerLit",
    )


if __name__ == "__main__":
    main()
