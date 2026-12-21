"""Linux peer-authenticated, one JSON line per connection. No public port."""

import json
import os
import socket
import socketserver
import sqlite3
import struct
import sys
import threading
from pathlib import Path

from powerlit_mcp.source import canonical

from .reader import Catalog, Problem
from .reader import need as require

MAX_REQUEST = 65536


class Unavailable(Exception):
    pass


def unique(entries):
    obj = dict(entries)
    require(len(obj) == len(entries))
    return obj


def line(conn, maximum):
    data = bytearray()
    while b"\n" not in data:
        block = conn.recv(min(4096, maximum + 1 - len(data)))
        require(block)
        data.extend(block)
        require(len(data) <= maximum)
    require(data.endswith(b"\n") and data.count(b"\n") == 1)
    return json.loads(data.decode("utf8"), object_pairs_hook=unique)


def peer(conn):
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", raw)[1]


def policy(identity, uid, endpoint):
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(3)
            conn.connect(str(endpoint))
            if peer(conn) != uid:
                raise Unavailable
            conn.sendall(canonical(identity) + b"\n")
            return line(conn, 65536)
    except (ValueError, OSError, RecursionError):
        raise Unavailable from None


def emit(event):
    print("CATALOG " + canonical(event).decode("utf8"), flush=True)


def reply(conn, server):
    if peer(conn) != server.uid:
        raise Problem("denied")
    q = line(conn, MAX_REQUEST)
    return server.engine.handle(q, server.authority, emit)


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        conn.settimeout(5)
        try:
            response = reply(conn, self.server)
        except Problem as exc:
            response = canonical({"ok": False, "error": str(exc)}) + b"\n"
        except (ValueError, TypeError, KeyError, RecursionError):
            response = b'{"ok":false,"error":"invalid"}\n'
        except (Unavailable, OSError, sqlite3.Error):
            response = b'{"ok":false,"error":"unavailable"}\n'
        try:
            conn.sendall(response)
        except OSError:
            pass


_LocalServer = getattr(socketserver, "UnixStreamServer", socketserver.BaseServer)


class Server(socketserver.ThreadingMixIn, _LocalServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, path, engine, uid, callback):
        if not hasattr(socket, "SO_PEERCRED"):
            raise RuntimeError("Linux Unix sockets required")
        self.callback = callback
        self.engine = engine
        self.uid = uid
        self.slots = threading.BoundedSemaphore(10)
        super().__init__(path, Request)

    def authority(self, identity):
        return policy(identity, self.uid, self.callback)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        print("CATALOG unavailable", file=sys.stderr, flush=True)


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Read-only local Unix socket service (Linux).")
    for name in ("socket", "callback", "database", "policy"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--legacy", type=Path, help="Explicit pre-approved editions only")
    parser.add_argument("--peer-user", required=True)
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("requires Linux peer credentials")
    import pwd

    uid = pwd.getpwnam(args.peer_user).pw_uid
    require(uid != os.geteuid() and os.geteuid() != 0)
    require(
        args.socket.is_absolute() and args.callback.is_absolute() and args.socket != args.callback
    )
    engine = Catalog(args.database, args.legacy, args.policy)
    # Let the service manager remove stale sockets. Never replace an unrelated listener.
    with Server(str(args.socket), engine, uid, args.callback) as service:
        args.socket.chmod(0o660)
        try:
            service.serve_forever()
        finally:
            args.socket.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
