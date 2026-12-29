"""A dedicated, read-only v1 JSON endpoint behind an authenticated Unix peer."""

import argparse
import contextlib
import json
import os
import secrets
import socket
import socketserver
import struct
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from powerlit_mcp.source import canonical

from .ingest import HEX
from .reader import Problem, source_snapshot
from .server import unique
from .swarm import GEN, OPERATIONS, PROJECT, Project, authenticate, edition, excluded

PREFIX = "/research/powerlit-swarm/v1/"
HEADER = "X-PowerLit-Swarm"
_log_lock = threading.Lock()
ERRORS = {
    "denied": 401,
    "invalid": 400,
    "stale_snapshot": 409,
    "stale_cursor": 409,
    "unavailable": 404,
    "catalog_unavailable": 503,
}


def operation(path):
    return next((op for op in OPERATIONS if path == PREFIX + op), "unknown")


def failure(log, op, category, status, error):
    # No exception text, input-derived paths, identities or request fields.
    with contextlib.suppress(Exception):  # The response must survive a broken log sink.
        log({"operation": op, "error": category, "event_id": secrets.token_hex(16)})
    return status, canonical({"ok": False, "error": error})


def read_body(headers, stream):
    if len(headers.get_all("Content-Length", [])) != 1 or "Transfer-Encoding" in headers:
        raise Problem("invalid")
    n = headers["Content-Length"]
    if not (n.isascii() and n.isdigit() and len(n) <= 4 and int(n) <= 4096):
        raise Problem("invalid")
    size = int(n)
    raw = bytearray()
    while len(raw) < size:
        block = stream.read(size - len(raw))
        if not block:
            raise Problem("invalid")
        raw.extend(block)
    if len(raw) != size or size < 2:
        raise Problem("invalid")
    return raw


def dispatch(engine, path, headers, stream, log):
    op = operation(path)
    try:
        # Drain exactly one bounded request before rejecting its route or credentials.
        # Clients can send the headers and body in separate writes to the Unix socket.
        raw = read_body(headers, stream)
        if op == "unknown":
            raise Problem("unavailable")
        if (
            len(headers.get_all(HEADER, [])) != 1
            or "Authorization" in headers
            or "Cookie" in headers
        ):
            raise Problem("denied")
        if len(headers.get_all("Content-Type", [])) != 1 or (
            headers.get_content_type() != "application/json"
        ):
            raise Problem("invalid")
        try:
            request = json.loads(raw.decode(), object_pairs_hook=unique)
        except (ValueError, RecursionError) as exc:
            raise Problem("invalid") from exc
        return 200, engine.handle(op, request, headers[HEADER], log)
    except Problem as exc:
        code = str(exc)
        if code not in ERRORS:
            code = "denied"
        return failure(log, op, code, ERRORS[code], code)
    except Exception:  # noqa: BLE001 - never echo an exception from protected input
        return failure(log, op, "internal", 503, "unavailable")


def record(event):
    with _log_lock:
        print("SWARM " + canonical(event).decode(), flush=True)


class Request(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_error(self, code, *args, **kwargs):
        if code == 501:
            if hasattr(self, "headers"):
                with contextlib.suppress(Problem, OSError):
                    read_body(self.headers, self.rfile)
            code = 405
        op = operation(getattr(self, "path", None))
        self.answer(*failure(record, op, "method" if code == 405 else "invalid", code, "invalid"))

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
        try:
            conn.settimeout(8)
            cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            if struct.unpack("3i", cred)[1] == self.peer:
                return True
        except (OSError, struct.error):
            pass
        failure(record, "unknown", "peer", 401, "denied")
        return False

    def process_request(self, conn, addr):
        if not self.slots.acquire(timeout=2):
            _, data = failure(record, "unknown", "busy", 503, "unavailable")
            try:
                # Discard only already-buffered input so the close does not reset
                # a typical small HTTP exchange. Never wait for an overloaded peer.
                conn.settimeout(0)
                with contextlib.suppress(BlockingIOError):
                    conn.recv(4096)
                conn.settimeout(0.25)
                conn.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n"
                    b"Content-Type: application/json\r\nCache-Control: private, no-store\r\n"
                    + f"Content-Length: {len(data)}\r\n\r\n".encode()
                    + data
                )
            except OSError:
                pass
            finally:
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
        failure(record, "unknown", "transport", 503, "unavailable")


def warm_inventory(project, db, policy, policy_rev):
    """Validate the status timestamp and populate one stable inventory before bind."""
    for attempt in range(2):
        rev = edition(db)
        int(rev[3])  # Same conversion as status.published_at.
        try:
            project.inventory(db, rev, policy_rev, excluded(policy))
            if edition(db) != rev:
                raise Problem("stale_snapshot")
            return
        except Problem as exc:
            if attempt or str(exc) != "stale_snapshot":
                raise


def configure(args):
    """Resolve the Linux peer and validate all local inputs before binding."""
    import pwd

    peer = pwd.getpwnam(args.peer).pw_uid
    if not hasattr(socket, "SO_PEERCRED"):
        raise ValueError("peer")
    # systemd owns and cleans the private RuntimeDirectory between runs.
    # Never unlink an existing endpoint, including a symlink or stale socket.
    if os.path.lexists(args.socket):
        raise ValueError("occupied")
    grant = json.loads(Path(args.grant).read_bytes(), object_pairs_hook=unique)
    if grant.get("enabled") is not False and not (
        grant.get("enabled") is True
        and grant.get("project") == PROJECT
        and grant.get("scope") == "library:read"
        and type(grant.get("expires")) is int
        and GEN.fullmatch(grant["id"])
        and HEX.fullmatch(grant["sha256"])
    ):
        raise ValueError("grant")
    _, _, policy, policy_rev = source_snapshot(Path(args.policy).read_bytes())
    project = Project(
        args.database,
        args.policy,
        lambda t: authenticate(args.grant, t),
        Path(args.signer).read_bytes(),
    )
    with contextlib.closing(project.connect()) as db:
        db.execute("SELECT pid,version,doi,title,availability,packed FROM papers LIMIT 0")
        warm_inventory(project, db, policy, policy_rev)
    return project, peer


def main():
    arg = argparse.ArgumentParser()
    for p in ("database", "policy", "grant", "signer", "socket", "peer"):
        arg.add_argument("--" + p, required=True)
    args = arg.parse_args()
    try:
        project, peer = configure(args)
        os.umask(0o117)
        with LocalServer(args.socket, Request) as srv:
            srv.peer = peer
            srv.slots = threading.BoundedSemaphore(3)
            srv.engine = project
            srv.serve_forever()
    except Exception:  # noqa: BLE001 - keep paths and account names out of startup logs.
        failure(record, "unknown", "service", 503, "unavailable")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
