"""Run the catalogue and batch reader with a separate service identity."""

import argparse
import os
from pathlib import Path

from powerlit_mcp.catalog.reader import Catalog
from powerlit_mcp.catalog.server import Server

from . import settings as cfg


def main():
    import pwd

    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("database", "policy", "editions"):
        parser.add_argument("--" + field, type=Path, required=field != "editions")
    args = parser.parse_args()
    uid = pwd.getpwnam(cfg.GATEWAY_USER).pw_uid
    if not uid or not os.geteuid() or uid == os.geteuid():
        parser.error("Use two distinct non-root accounts")
    engine = Catalog(args.database, args.editions, args.policy)
    engine.source()
    if os.path.lexists(cfg.MEMBER):
        parser.error("Reader socket already exists")
    with Server(str(cfg.MEMBER), engine, uid, cfg.RUNTIME / "access.sock") as srv:
        cfg.MEMBER.chmod(0o660)
        srv.serve_forever()


if __name__ == "__main__":
    main()
