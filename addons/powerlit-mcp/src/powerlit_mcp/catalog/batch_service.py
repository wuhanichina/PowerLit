"""Optional Linux batch-only v2 listener. The gateway remains the authority."""

import argparse
import os
import sys
import threading
from contextlib import closing
from pathlib import Path

from .reader import Catalog, need
from .server import Server


class BatchReader(Catalog):
    """Expose just the two batch operations alongside an unchanged search listener."""

    def __init__(self, path, editions, policy):
        super().__init__(path, editions, policy)
        self._log_lock = threading.Lock()

    def handle(self, q, callback, log):
        need(isinstance(q, dict) and q.get("tool") in ("catalog.list_papers", "read_papers"))

        def emit(event):
            with self._log_lock:
                log(event)

        return super().handle(q, callback, emit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("socket", "callback", "database", "policy"):
        parser.add_argument("--" + field, required=True, type=Path)
    parser.add_argument("--editions", type=Path, help="Optional pre-approved editions manifest")
    parser.add_argument("--peer-user", required=True)
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("requires Linux peer credentials")
    import pwd

    uid = pwd.getpwnam(args.peer_user).pw_uid
    need(uid != os.geteuid() and uid != 0 and os.geteuid() != 0)
    need(args.socket.is_absolute() and args.callback.is_absolute())
    need(args.socket != args.callback and not os.path.lexists(args.socket))
    engine = BatchReader(args.database, args.editions, args.policy)
    engine.source()
    with closing(engine.open()) as db:
        need(db.execute("SELECT generation FROM publication WHERE id=1").fetchone())
    # The service manager owns and cleans up the private runtime directory.
    with Server(str(args.socket), engine, uid, args.callback) as service:
        service.slots = threading.BoundedSemaphore(4)
        args.socket.chmod(0o660)
        service.serve_forever()


if __name__ == "__main__":
    main()
