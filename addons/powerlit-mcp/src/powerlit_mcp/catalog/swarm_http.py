"""A dedicated, read-only v1 JSON endpoint behind an authenticated Unix peer."""

import argparse
import json
import os
import socket
import socketserver
import struct
import sys
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from powerlit_mcp.source import canonical

from .reader import Problem
from .server import unique
from .swarm import Project, authenticate

PREFIX = "/research/powerlit-swarm/v1/"
HEADER = "X-PowerLit-Swarm"
ERRORS = {
    "denied": 401,
    "invalid": 400,
    "stale_snapshot": 409,
    "stale_cursor": 409,
    "unavailable": 404,
}


def dispatch(engine, path, headers, stream, log):
    if path not in {PREFIX + op for op in ("status", "papers", "read")}:
        return 404, b'{"ok":false,"error":"unavailable"}'
    if len(headers.get_all(HEADER, [])) != 1 or headers.get_all("Authorization", []):
        return 401, b'{"ok":false,"error":"denied"}'
    try:
        if (
            len(headers.get_all("Content-Length", [])) != 1
            or "Transfer-Encoding" in headers
            or len(headers.get_all("Content-Type", [])) != 1
            or headers.get_content_type() != "application/json"
        ):
            raise Problem("invalid")
        n = headers["Content-Length"]
        if not (n.isascii() and n.isdigit() and len(n) <= 4 and 2 <= int(n) <= 4096):
            raise Problem("invalid")
        raw = stream.read(int(n))
        if len(raw) != int(n):
            raise Problem("invalid")
        try:
            request = json.loads(raw.decode(), object_pairs_hook=unique)
        except (ValueError, RecursionError) as exc:
            raise Problem("invalid") from exc
        return 200, engine.handle(path[len(PREFIX) :], request, headers[HEADER], log)
    except Problem as exc:
        code = str(exc)
        if code not in ERRORS:
            code = "denied"
        return ERRORS[code], canonical({"ok": False, "error": code})
    except Exception:  # noqa: BLE001 - never echo an exception from protected input
        return 503, b'{"ok":false,"error":"unavailable"}'


def record(event):
    print("SWARM " + canonical(event).decode(), flush=True)


class Request(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_error(self, code, *args, **kwargs):
        self.answer(405 if code == 501 else code, b'{"ok":false,"error":"invalid"}')

    def answer(self, code, data):
        self.close_connection = True
        self.send_response_only(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_POST(self):
        self.answer(*dispatch(self.server.engine, self.path, self.headers, self.rfile, record))


class LocalServer(
    socketserver.ThreadingMixIn, getattr(socketserver, "UnixStreamServer", socketserver.BaseServer)
):
    daemon_threads = True
    request_queue_size = 24

    def verify_request(self, conn, _addr):
        conn.settimeout(8)
        cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", cred)[1] == self.peer

    def process_request(self, conn, addr):
        if not self.slots.acquire(timeout=2):
            self.shutdown_request(conn)
            return
        try:
            super().process_request(conn, addr)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, conn, addr):
        try:
            super().process_request_thread(conn, addr)
        finally:
            self.slots.release()

    def handle_error(self, *_args):
        print("transport error", file=sys.stderr, flush=True)


def main():
    import pwd

    arg = argparse.ArgumentParser()
    for p in ("database", "policy", "grant", "signer", "socket", "peer"):
        arg.add_argument("--" + p, required=True)
    args = arg.parse_args()
    project = Project(
        args.database,
        args.policy,
        lambda t: authenticate(args.grant, t),
        Path(args.signer).read_bytes(),
    )
    os.umask(0o117)
    with LocalServer(args.socket, Request) as srv:
        srv.peer = pwd.getpwnam(args.peer).pw_uid
        srv.slots = threading.BoundedSemaphore(3)
        srv.engine = project
        srv.serve_forever()


if __name__ == "__main__":
    main()
