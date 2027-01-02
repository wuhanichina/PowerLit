import json
import socket
import struct

from . import settings as cfg


def peer(connection):
    import pwd

    _, ident, _ = struct.unpack(
        "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
    )
    return ident == pwd.getpwnam(cfg.READER_USER).pw_uid


def member_channel(packet):
    return unix_authorized(packet, str(cfg.MEMBER))


def unix_authorized(packet, endpoint=str(cfg.CATALOG)):
    if packet.get("v") != 2:
        raise ValueError("invalid_request")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(8)
        s.connect(endpoint)
        if not peer(s):
            raise ValueError("service_unavailable")
        s.sendall(json.dumps(packet, ensure_ascii=False).encode() + b"\n")
        with s.makefile("rb") as f:
            raw = f.readline(1048577)
        if len(raw) > 1048576 or not raw.endswith(b"\n"):
            raise ValueError("invalid_evidence")
        return json.loads(raw)
