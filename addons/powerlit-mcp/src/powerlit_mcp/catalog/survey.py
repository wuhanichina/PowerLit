"""Report catalogue and source-policy coverage without exporting records or applying grants."""

import argparse
import contextlib
import json
import sqlite3
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from .reader import Catalog, current_policy


def summary(db_path, policy_path, legacy_path=None):
    catalog = Catalog(db_path, legacy_path, policy_path)
    policy = current_policy(policy_path)
    blocked = set(policy["withdrawn"])
    private = set(policy.get("private", []))
    counts = Counter()
    states = Counter()
    with contextlib.closing(catalog.open()) as db:
        db.execute("BEGIN")
        generation, updated = db.execute(
            "SELECT generation,updated FROM publication WHERE id=1"
        ).fetchone()
        for pid, ver, availability, doi in db.execute(
            "SELECT pid,version,availability,doi FROM papers"
        ):
            states[availability] += 1
            counts["papers"] += 1
            counts["missing_doi"] += int(not doi)
            if pid in blocked:
                counts["withdrawn"] += 1
                continue
            if pid in private:
                counts["private"] += 1
                continue
            counts["discoverable"] += 1
            if availability != "ready":
                continue
            approved = policy["grants"].get(pid + ":" + ver, {})
            known = (pid, ver) in catalog.legacy
            if approved.get("read", known) is True:
                counts["eligible_read"] += 1
                if approved.get("agent", known) is True:
                    counts["eligible_agent"] += 1
            else:
                counts["owner_only_ready"] += 1
    if current_policy(policy_path) != policy:
        raise ValueError("Source policy changed, retry")
    return {
        "generation": generation,
        "published_at": int(updated),
        "states": dict(states),
        "counts": {
            k: counts[k]
            for k in (
                "papers",
                "missing_doi",
                "withdrawn",
                "private",
                "discoverable",
                "eligible_read",
                "eligible_agent",
                "owner_only_ready",
            )
        },
    }


def licence_hints(database):
    """Review hints from local bibliographic records only. Never generates a permission."""
    result = Counter()
    with contextlib.closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as db:
        db.execute("pragma query_only=on")
        db.execute("pragma trusted_schema=off")
        for (raw,) in db.execute("SELECT raw_json FROM papers"):
            result["records"] += 1
            try:
                doc = json.loads(raw)
            except (TypeError, ValueError):
                result["unreadable"] += 1
                continue
            grants = doc.get("license") if type(doc) is dict else None
            if not grants:
                continue
            result["has_license_field"] += 1
            for grant in grants if type(grants) is list else [grants]:
                value = grant.get("URL") if type(grant) is dict else grant
                if type(value) is not str:
                    continue
                try:
                    url = urlsplit(value)
                    if url.scheme in ("https", "http") and url.hostname in (
                        "creativecommons.org",
                        "www.creativecommons.org",
                    ):
                        result["cc_link"] += 1
                        break
                except ValueError:
                    continue
    return {k: result[k] for k in ("records", "has_license_field", "cc_link", "unreadable")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--papers", type=Path, help="Local metadata database with raw_json")
    parser.add_argument("--database", type=Path)
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--legacy", type=Path)
    args = parser.parse_args()
    if args.papers and not any((args.database, args.legacy, args.policy)):
        data = licence_hints(args.papers)
    elif not args.papers and args.database and args.policy:
        data = summary(args.database, args.policy, args.legacy)
    else:
        parser.error("choose --papers or --database with --policy and optional --legacy")
    print(json.dumps(data, sort_keys=True))


if __name__ == "__main__":
    main()
