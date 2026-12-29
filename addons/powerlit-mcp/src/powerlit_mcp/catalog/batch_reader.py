"""Read-only v2 catalogue extensions. Reuse current identities and source policy."""

import contextlib
import json
import secrets
import time
from datetime import UTC, datetime

from powerlit_mcp import batch
from powerlit_mcp.source import canonical, digest

from .ingest import unpack
from .reader import HEX32, MAX_PAYLOAD, Problem, edition_log, need


def _catalog_scope(engine, callback, identity):
    auth = engine.authorize(callback, identity)
    need(not auth.get("filters") and auth.get("allowed_parts") is None)
    if identity["project"]:
        need(auth["mode"] in ("none", "subset"))
    else:
        need(auth["mode"] == "all" and auth.get("read") is True and auth.get("allow", True) is True)
    scope = engine.grants(callback, identity, auth)
    expiry = getattr(scope, "expires_at", 0)
    if expiry and (not auth["expires_at"] or expiry < auth["expires_at"]):
        auth = auth | {"expires_at": expiry}
    return auth, scope


def _same(before, after):
    for field in (
        "scope_rev",
        "mode",
        "principal_role",
        "read",
        "allow",
        "filters",
        "allowed_parts",
    ):
        need(before.get(field) == after.get(field), "scope_changed")
    for rule in (before, after):
        need(not rule["expires_at"] or rule["expires_at"] > time.time(), "scope_changed")


def _visible(policy, role, pid, version):
    if pid in policy["withdrawn"]:
        return False
    if role != "owner" and pid in policy.get("private", []):
        return False
    if role == "trusted_reader":
        rule = policy["grants"].get(pid + ":" + version)
        return rule is None or rule.get("read") is True
    return True


def _listing(engine, db, scope, role, policy, snapshot):
    with engine._page_lock:
        cached = engine._batch_listing
    if cached and cached[0] == snapshot:
        return cached[1:]
    # A scoped reader only touches the editions on their own catalogue.
    query = "SELECT p.pid,p.version,p.title,p.doi,p.availability FROM "
    if scope is None:
        source = db.execute(query + "papers p")
    else:
        source = db.execute(
            query + "json_each(?) s CROSS JOIN papers p "
            "ON p.pid=json_extract(s.value,'$[0]') AND coalesce(p.version,'')=json_extract(s.value,'$[1]')",
            (json.dumps(list(scope)),),
        )
    rows = []
    for row in source:
        pid, ver = row["pid"], row["version"] or ""
        if not _visible(policy, role, pid, ver):
            continue
        readable = scope is None or scope[pid, ver]
        if role not in ("owner", "trusted_reader"):
            rule = policy["grants"].get(pid + ":" + ver, {})
            readable = readable and rule.get("read", (pid, ver) in engine.legacy) is True
        state = row["availability"]
        if state == "ready":
            need(ver, "catalog_unavailable")
        else:
            need(state in ("metadata_only", "needs_review", "local_only"), "catalog_unavailable")
            ver = ""
        if state == "ready" and not readable:
            state = "local_only"
        rows.append(
            {
                "paper_id": pid,
                "version": ver,
                "title": row["title"],
                "doi": row["doi"] or "",
                "availability": state,
            }
        )
    rows.sort(key=lambda r: r["paper_id"])
    summary = batch.inventory(rows)
    # One bounded last listing, never credentials or text. An exact match
    # requires the same generation, policy, principal and live scope.
    if len(rows) <= 50000:
        with engine._page_lock:
            engine._batch_listing = (snapshot, rows, summary)
    return rows, summary


def _approve(engine, callback, who, pid, ver, role):
    a = engine.authorize(callback, who, pid, ver)
    # Match the scope of the catalogue that declared this edition readable.
    need(a["mode"] == ("subset" if who["project"] else "all"))
    need(a["principal_role"] == role and a.get("read") is True)
    need(not a.get("filters") and a.get("allowed_parts") is None)
    return a


def _generation(db):
    r = db.execute("SELECT generation FROM publication WHERE id=1").fetchone()
    need(r and HEX32.fullmatch(r[0]), "unavailable")
    return r[0]


def _run(engine, q, who, callback, log):
    listing = q["tool"] == "catalog.list_papers"
    op = "catalog" if who["project"] else "select"
    need(not who["task"] and not who["agent"])
    need(who["operation"] == (op if listing else "read"))
    identity = who | {"operation": op}
    keys = {"tool", "snapshot", "cursor", "limit"} | set(who)
    requested = q.get("snapshot", "")
    cursor = q.get("cursor", "")
    limit = q.get("limit", 50 if listing else 16000)
    if listing:
        need(q.keys() <= keys)
        batch.validate_list(requested, cursor, limit)
    else:
        need(q.keys() <= keys | {"papers"})
        batch.validate_read(requested, q.get("papers"), cursor, limit)

    auth, scope = _catalog_scope(engine, callback, identity)
    role = auth["principal_role"]
    policy, source_rev = engine.source()
    # Bind even if a defective host forgets to change its revision on a membership edit.
    scope_hash = digest(canonical(sorted(scope.items()))) if scope is not None else None
    approvals = []
    with contextlib.closing(engine.open()) as db:
        gen = _generation(db)
        snapshot = digest(
            canonical(
                [
                    "batch-v1",
                    gen,
                    source_rev,
                    identity,
                    role,
                    auth["mode"],
                    auth["scope_rev"],
                    scope_hash,
                ]
            )
        )
        need(not requested or requested == snapshot, "stale_snapshot")
        if listing:
            rows, summary = _listing(engine, db, scope, role, policy, snapshot)
            result = batch.list_page(rows, snapshot, cursor, limit, engine.key, summary=summary)
        else:
            # Verify the whole batch before acquiring any original text. This
            # includes papers beyond the current response's character budget.
            for ref in q["papers"]:
                pid, ver = ref["paper_id"], ref["version"]
                need(scope is None or scope.get((pid, ver)) is True)
                need(_visible(policy, role, pid, ver))
                a = _approve(engine, callback, who, pid, ver, role)
                approvals.append((pid, ver, a))
                row = db.execute(
                    "SELECT pid,version,title,coalesce(authors,'') AS authors,"
                    "coalesce(venue,'') AS venue,year,doi,availability "
                    "FROM papers WHERE pid=? AND version=?",
                    (pid, ver),
                ).fetchone()
                need(
                    row is not None
                    and engine.visible(row, role, True, policy)["capabilities"]["read"]
                )

            def load(pid, ver):
                data = db.execute(
                    "SELECT packed FROM papers WHERE pid=? AND version=? AND availability='ready'",
                    (pid, ver),
                ).fetchone()
                need(data and data[0])
                return unpack(data[0])

            result = batch.read_page(q["papers"], snapshot, cursor, limit, engine.key, load)
            for part in result["items"]:
                ref = part["paper_id"] + ":" + part["version"]
                part["source_grant_id"] = (
                    policy["grants"].get(ref, {}).get("grant_id", part["version"])
                )

    receipt = secrets.token_hex(12)
    utc = datetime.now(UTC).isoformat()
    raw = canonical(
        dict(result, ok=True, source_rev=source_rev, receipt=receipt, generation=gen, utc=utc)
    )
    need(len(raw) + 1 <= MAX_PAYLOAD, "unavailable")
    # An earlier edition may expire while later editions are still being
    # checked. Check both rounds immediately before recording the response.
    deadlines = [auth["expires_at"]]
    for pid, ver, prior in approvals:
        current = _approve(engine, callback, who, pid, ver, role)
        _same(prior, current)
        deadlines.extend((prior["expires_at"], current["expires_at"]))
    final, latest = _catalog_scope(engine, callback, identity)
    _same(auth, final)
    deadlines.append(final["expires_at"])
    need(scope == latest and engine.source()[1] == source_rev, "scope_changed")
    with contextlib.closing(engine.open()) as db:
        need(gen == _generation(db), "stale_snapshot")
    editions = [(r["paper_id"], r["version"]) for r in result["items"]]
    now = time.time()
    need(all(not deadline or deadline > now for deadline in deadlines), "scope_changed")
    log(
        dict(
            utc=utc,
            receipt=receipt,
            generation=gen,
            source_rev=source_rev,
            who=digest(canonical(who)),
            tool=q["tool"],
            operation=who["operation"],
            count=len(editions),
            **edition_log(editions),
            response_sha256=digest(raw),
        )
    )
    return raw + b"\n"


def handle_batch(engine, q, who, callback, log):
    try:
        return _run(engine, q, who, callback, log)
    except ValueError as exc:
        reason = str(exc)
        if reason in {"invalid_request", "stale_cursor", "response_too_large"}:
            raise Problem(reason) from None
        raise Problem("unavailable") from None
