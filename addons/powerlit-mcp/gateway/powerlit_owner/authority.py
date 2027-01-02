import json
import os
import socketserver
import threading

from . import evidence, member
from . import settings as cfg

SOCKET = cfg.RUNTIME / "access.sock"


def policy(db, q):
    if (
        q.get("v") != 2
        or any(q.get(k) != "" for k in ("project", "agent", "task", "cursor"))
        or q.get("operation") not in ("read", "select")
    ):
        return {"ok": False}
    uid = q.get("subject")
    if not isinstance(uid, str) or not uid:
        return {"ok": False}
    if not member.lookup(db, subject=uid):
        if cfg.EXTERNAL_OWNER:
            return {"ok": False}
        from . import grants as g

        try:
            g.owner(db, subject=uid)
        except g.Problem:
            return {"ok": False}
        return {
            "ok": True,
            "allow": True,
            "read": True,
            "mode": "all",
            "principal_role": "owner",
            "scope_rev": "admin-v1-" + uid + "-" + q["operation"],
            "expires_at": 0,
            "next_cursor": "",
            "papers": [],
        }
    return {
        "ok": True,
        "allow": True,
        "read": True,
        "mode": "all",
        "principal_role": "trusted_reader",
        "scope_rev": "member-v1-" + uid + "-" + q["operation"],
        "expires_at": 0,
        "next_cursor": "",
        "papers": [],
    }


def start(db):
    import grp

    class Callback(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(3)
            if not evidence.peer(self.connection):
                return
            q = json.loads(self.rfile.readline(65537))
            self.wfile.write(json.dumps(policy(db, q)).encode() + b"\n")

    srv = socketserver.UnixStreamServer(str(SOCKET), Callback)
    os.chown(SOCKET, -1, grp.getgrnam(cfg.READER_GROUP).gr_gid)
    SOCKET.chmod(0o660)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
