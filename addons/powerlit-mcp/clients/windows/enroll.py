"""One-time enrollment in a private copy, using a host-provided verifier channel."""

import hashlib
import os
import secrets
import sys
import time
from pathlib import Path

if __package__:
    from . import powerlit_device as device
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import powerlit_device as device


def enroll(name, provision):
    """The administrator supplies provision(name, verifier_bytes) -> grant metadata.

    Only the verifier and a fixed device name go through that protected channel.
    A failed handoff leaves a non-active record for operator reconciliation.
    """
    device.require_host()
    client = device.Device(name)
    device.require(os.name == "nt")
    device.require(
        not any((p / ".git").exists() for p in (client.directory, *client.directory.parents))
    )
    with device.lock(name, client.directory):
        device.require(not os.path.lexists(client.file))
        initial = "plrefresh_" + secrets.token_urlsafe(32)
        state = {
            "state": "provisioning",
            "client_id": client.cid,
            "resource": client.url,
            "scope": device.SCOPE,
            "refresh": initial,
            "access": "",
            "rotations": 0,
            "until": 0,
        }
        client.save(state)
        device.require(client.load() == state)
        verifier = hashlib.sha256(initial.encode("ascii")).hexdigest().encode("ascii")
        grant = provision(name, verifier + b"\n")
        device.require(
            type(grant) is dict
            and grant.get("ok") is True
            and grant.get("active") is True
            and grant.get("client_id") == client.cid
            and grant.get("resource") == client.url
            and grant.get("scope") == device.SCOPE
            and type(grant.get("expires_at")) is int
            and grant["expires_at"] > time.time()
            and type(grant.get("grant_id")) is str
            and 0 < len(grant["grant_id"]) <= 256
        )
        active = state | {"state": "active", "issued_at": int(time.time()), "id": grant["grant_id"]}
        client.save(active)
        device.require(client.load() == active)
