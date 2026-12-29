"""Personal Windows MCP credential helper. No network listener or persistent background task."""

import contextlib
import ctypes as ct
import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import tempfile
import time
from ctypes import wintypes as wt
from pathlib import Path
from urllib.parse import urlencode

if os.name == "nt":
    import msvcrt

ROOT = Path(__file__).resolve().parent
HOST = "powerlit.example.invalid"
BASE = "https://" + HOST + "/research/powerlit"
SCOPE = "powerlit:read offline_access"
NAMES = ("claude", "gemini")
NAME = "powerlit_remote"


class Unavailable(Exception):
    pass


def require(value):
    if not value:
        raise Unavailable()


def resource(name):
    require(name in NAMES)
    return f"{BASE}/{name}/mcp"


def client_id(name):
    require(name in NAMES)
    return f"powerlit-{name}-device"


class Blob(ct.Structure):
    _fields_ = [("n", wt.DWORD), ("data", ct.c_void_p)]


def protect(value, name, *, decode=False):
    """Current Windows user + machine. Entropy binds the sealed file to one service."""
    require(os.name == "nt")
    data = ct.create_string_buffer(value)
    context = b"PowerLit-device-v1\0" + resource(name).encode("ascii")
    buf = ct.create_string_buffer(context)
    src = Blob(len(value), ct.addressof(data))
    domain = Blob(len(context), ct.addressof(buf))
    dst = Blob()
    crypt = ct.WinDLL("crypt32", use_last_error=True)
    fn = crypt.CryptUnprotectData if decode else crypt.CryptProtectData
    fn.argtypes = [
        ct.POINTER(Blob),
        ct.c_void_p,
        ct.POINTER(Blob),
        ct.c_void_p,
        ct.c_void_p,
        wt.DWORD,
        ct.POINTER(Blob),
    ]
    fn.restype = wt.BOOL
    free = ct.WinDLL("kernel32").LocalFree
    free.argtypes = [ct.c_void_p]
    free.restype = ct.c_void_p
    try:
        require(fn(ct.byref(src), None, ct.byref(domain), None, None, 1, ct.byref(dst)))
        return ct.string_at(dst.data, dst.n)
    finally:
        ct.memset(ct.addressof(data), 0, len(value))
        if dst.data:
            ct.memset(dst.data, 0, dst.n)
            free(dst.data)


def unique(items):
    obj = dict(items)
    require(len(obj) == len(items))
    return obj


@contextlib.contextmanager
def lock(name, directory):
    require(os.name == "nt" and name in NAMES)
    until = time.monotonic() + 6
    with (directory / (name + ".lock")).open("a+b") as f:
        f.seek(0)
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= until:
                    raise Unavailable() from None
                time.sleep(0.055)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def require_host():
    require(not HOST.lower().rstrip(".").endswith(".invalid"))


def post(
    url, payload, headers, *, timeout=12, max_bytes=4 * 1024 * 1024, before_send=None, deadline=None
):
    """Only the pinned HTTPS origin. Never follow a redirect or log response data."""
    require_host()
    require(url in {resource(x) for x in NAMES} | {BASE + "/oauth/token"})
    tls = ssl.create_default_context()
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    if deadline is not None:
        remaining = deadline - time.monotonic()
        require(remaining >= 3.0)
        timeout = min(timeout, remaining - 2.25)
    conn = http.client.HTTPSConnection(HOST, timeout=timeout, context=tls)
    try:
        if before_send is not None:
            conn.connect()
            if deadline is not None:
                require(deadline - time.monotonic() >= 2.5)
                conn.sock.settimeout(min(timeout, deadline - time.monotonic() - 0.75))
            before_send()
        conn.request("POST", url.removeprefix("https://" + HOST), payload, headers)
        r = conn.getresponse()
        require(r.status in (200, 202, 400, 401, 403))
        data = r.read(max_bytes + 1)
        require(len(data) <= max_bytes)
        if r.status != 200:
            if url == BASE + "/oauth/token" and r.status in (400, 401, 403):
                try:
                    err = json.loads(data.decode(), object_pairs_hook=unique)
                except (ValueError, Unavailable):
                    err = None
                if isinstance(err, dict) and err.get("error") == "invalid_grant":
                    return r.status, {"error": "invalid_grant"}
            return r.status, None
        require(r.getheader("Content-Type", "").split(";")[0].strip().lower() == "application/json")
        parsed = json.loads(data.decode(), object_pairs_hook=unique)
        require(isinstance(parsed, dict))
        return r.status, parsed
    finally:
        conn.close()


def token(value, prefix):
    require(type(value) is str and re.fullmatch(prefix + r"_[A-Za-z0-9_-]{43}", value))
    return value


class Device:
    def __init__(self, name, directory=ROOT, send=post):
        self.name = name
        self.url = resource(name)
        self.cid = client_id(name)
        self.directory = Path(directory)
        self.file = self.directory / (name + ".dpapi")
        self.send = send

    def save(self, state):
        data = protect(
            json.dumps(state, allow_nan=False, separators=(",", ":")).encode(), self.name
        )
        # File-level checksum for accidental corruption of the local ciphertext.
        data = b"PLD1" + hashlib.sha256(data).digest() + data
        with tempfile.NamedTemporaryFile(dir=self.directory, delete=False) as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(f.name, self.file)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.06)

    def load(self):
        require(
            self.file.is_file() and not self.file.is_symlink() and self.file.stat().st_size < 32768
        )
        envelope = self.file.read_bytes()
        require(envelope[:4] == b"PLD1" and len(envelope) > 36)
        require(hashlib.sha256(envelope[36:]).digest() == envelope[4:36])
        s = json.loads(protect(envelope[36:], self.name, decode=True), object_pairs_hook=unique)
        require(s["resource"] == self.url and s["client_id"] == self.cid and s["scope"] == SCOPE)
        return s

    def access(self, *, rejected=None, rotate=False, deadline=None):
        with lock(self.name, self.directory):
            s = self.load()
            require(s["state"] == "active")
            old = s.get("access", "")
            if not rotate and old and old != rejected and s["until"] > time.time() + 150:
                return token(old, "placcess")
            r = token(s["refresh"], "plrefresh")
            request = urlencode(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": r,
                    "client_id": self.cid,
                    "resource": self.url,
                }
            ).encode()
            # Establish TLS before consuming the refresh token. A lost response
            # must never cause automatic replay of a possibly spent credential.
            sent = False

            def mark():
                nonlocal sent
                if deadline is not None:
                    require(deadline - time.monotonic() >= 2.25)
                self.save(
                    s
                    | {
                        "state": "pending",
                        "pending_since": int(time.time()),
                        "access": "",
                        "until": 0,
                    }
                )
                sent = True

            started = int(time.time())
            url = BASE + "/oauth/token"
            hdr = {
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            }
            if deadline is not None:
                require(deadline - time.monotonic() >= 3.0)
            if self.send is post:
                status, reply = post(
                    url,
                    request,
                    hdr,
                    timeout=5,
                    max_bytes=8192,
                    before_send=mark,
                    deadline=deadline,
                )
            else:
                mark()
                status, reply = self.send(url, request, hdr, timeout=5, max_bytes=8192)
            require(sent)
            if status in (400, 401, 403) and reply == {"error": "invalid_grant"}:
                self.save(s | {"state": "denied", "access": "", "refresh": "", "until": 0})
                raise Unavailable()
            require(status == 200 and isinstance(reply, dict))
            require(
                reply.get("token_type", "").lower() == "bearer"
                and reply.get("resource") == self.url
            )
            require(reply.get("scope") == SCOPE)
            access = token(reply.get("access_token"), "placcess")
            refresh = token(reply.get("refresh_token"), "plrefresh")
            life = reply.get("expires_in")
            require(refresh != r and type(life) is int and 0 < life <= 3600)
            new = s | {
                "access": access,
                "refresh": refresh,
                "until": started + life,
                "state": "active",
                "rotated_at": started,
                "rotations": s.get("rotations", 0) + 1,
            }
            self.save(new)
            require(self.load() == new)
            return access

    def exchange(self, msg):
        raw = json.dumps(msg, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode()
        require(len(raw) <= 65536)
        prior = None
        for _ in range(2):
            access = self.access(rejected=prior)
            status, reply = self.send(
                self.url,
                raw,
                {
                    "Authorization": "Bearer " + access,
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
                timeout=36,
            )
            if status != 401:
                require(status == 200 or (status == 202 and "id" not in msg))
                return reply
            prior = access
        raise Unavailable()


def headers():
    require(os.environ.get("CLAUDE_CODE_MCP_SERVER_NAME") == NAME)
    require(os.environ.get("CLAUDE_CODE_MCP_SERVER_URL") == resource("claude"))
    require(not sys.stdout.isatty())
    t = Device("claude").access(deadline=time.monotonic() + 8.1)
    sys.stdout.write(json.dumps({"Authorization": "Bearer " + t}) + "\n")
    sys.stdout.flush()


def main():
    require_host()
    require(os.name == "nt" and len(sys.argv) == 2)
    if sys.argv[1] == "claude":
        headers()
    elif sys.argv[1] == "gemini":
        sys.path.insert(0, str(ROOT))
        import gem_stdio

        gem_stdio.main(Device("gemini").exchange)
    else:
        raise Unavailable()


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001 - never print a credential-bearing transport exception.
        print("PowerLit connection unavailable. Check device access.", file=sys.stderr)
        raise SystemExit(1) from None
