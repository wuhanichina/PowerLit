"""Compare a validated PowerLit scan with the last *acknowledged* catalogue."""

from dataclasses import asdict

from .source import PowerLitSourceReader, canonical, digest
from .transport import atomic, store


def object_map(catalog):
    return {pid: v["key"] for pid, v in catalog.items()}


def checkpoint(owner):
    return {"owner": owner, "seq": 0, "head": None, "catalog": {}}


def _entry(paper, old, stats):
    original = next((m.version for m in paper.materials if m.kind == "original"), None)
    previous = old.get("analysis_bases", {})
    bases = {}
    kept = []
    for material in paper.materials:
        if material.kind == "analysis":
            # Never re-label legacy AI text as derived from a newer transcription.
            base = previous.get(material.version, original)
            bases[material.version] = base
            if base != original:
                stats["stale_analysis"] += 1
                continue
        kept.append(material)
    paper.materials = kept
    data = canonical(asdict(paper))
    return data, {"key": digest(data), "original": original, "analysis_bases": bases}


def _signature(src, row, examples):
    stamps = []
    for column in ("parsed_json_path", "analysis_json_path", "paper_card_json_path"):
        if row.get(column):
            try:
                path, _ = src.path(row[column])
                s = path.stat()
            except (OSError, ValueError):
                return None
            stamps.append([column, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino])
    return digest(canonical([row, examples, stamps]))


def stage(cfg, ack, confirm_deletes, verify_all):
    src = PowerLitSourceReader(cfg)
    old = ack["catalog"]
    target = {}
    details_seen = 0
    stats = {
        k: 0 for k in ("added", "updated", "deleted", "held", "awaiting_delete", "stale_analysis")
    }
    stamps = {}
    stats["unchanged_inputs"] = 0

    def reuse(pid, row, examples):
        stamp = stamps[pid] = _signature(src, row, examples)
        if not verify_all and stamp and old.get(pid, {}).get("stamp") == stamp:
            target[pid] = old[pid]
            stats["unchanged_inputs"] += 1
            return True
        return False

    for paper in src.papers(reuse=reuse):
        pid = paper.id
        prior = old.get(pid, {})
        # A missing/truncated registered file is not proof of deletion.
        failures = src.details[details_seen:]
        details_seen = len(src.details)
        if any(d["problem"] != "stale_example" for d in failures):
            stats["held"] += 1
            if prior:
                target[pid] = prior
            continue
        data, entry = _entry(paper, prior, stats)
        entry["stamp"] = stamps[pid]
        if prior.get("original") and not entry["original"] and not confirm_deletes:
            stats["awaiting_delete"] += 1
            target[pid] = prior
            continue
        target[pid] = entry
        if entry["key"] != prior.get("key"):
            store(cfg.outbox, data)
            stats["updated" if prior else "added"] += 1
    if src.issues["bad_authors"]:
        raise ValueError("invalid metadata: retry after correction")
    missing = old.keys() - target.keys()
    if not confirm_deletes:
        stats["awaiting_delete"] += len(missing)
        target.update((pid, old[pid]) for pid in missing)
    stats["deleted"] = len(old.keys() - target.keys())
    stats["issues"] = dict(src.issues)
    stats["scanned"] = src.counts["papers"]
    before, after = object_map(old), object_map(target)
    if before == after:
        if target != old and ack["seq"]:
            atomic(cfg.outbox / "ack.json", canonical({**ack, "catalog": target}))
        return None, stats
    batch = {
        "format": 1,
        "owner": ack["owner"],
        "seq": ack["seq"] + 1,
        "previous": ack["head"],
        "put": {pid: k for pid, k in after.items() if before.get(pid) != k},
        "delete": sorted(before.keys() - after.keys()),
        "root": digest(canonical(after)),
        "issues": stats["issues"],
    }
    data = canonical(batch)
    head = digest(data)
    # The pending pointer is written last. Restart always sends these exact bytes.
    atomic(cfg.outbox / "batches" / head, data)
    pending = {"owner": ack["owner"], "seq": batch["seq"], "head": head, "catalog": target}
    atomic(cfg.outbox / "pending.json", canonical({"next": pending, "scan": stats}))
    return pending, stats
