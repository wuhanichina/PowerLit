"""Validate published PowerLit receipt metadata, re-running the actual queries on the pinned source.

No credentials are opened. A returned fragment does not establish that it was read or that it
entails an opinion. Submission checks must be joined against the final Hub records separately.
"""

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from .review import ReviewPlan
from .review_source import Source, check


def load(path):
    return json.loads(path.read_bytes())


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def case_key(x):
    return (x["role"], x["round"], x["prompt"])


def validate_event(record, event, source):
    for key in (
        "role",
        "tool",
        "receipt",
        "utc",
        "generation",
        "version",
        "doi",
        "parts",
        "item_digests",
    ):
        check(record[key] == event[key], key + " differs in server log")
    params = record["params"]
    key = event["tool"]
    check(record["case"] == source.plan.case, "case")
    check(event["limit"] == (params.get("limit", 5) if "query" in params else None), "limit")
    check(event["radius"] == (params.get("radius", 1) if key == "context" else None), "radius")
    check(
        event["query_sha256"] == (digest(params["query"]) if "query" in params else None), "query"
    )
    check(event["selection"] == params.get("section", ""), "section filter")
    if key in ("fetch", "context"):
        requested = params.get("part") or int(params["id"].split(".")[-1])
        check(requested == event["request_part"], "requested part")
    source.assert_request(key, params, event["parts"])


def verify_log(log, source, generation, local_grants):
    server = {}
    plan = source.plan
    REVIEWERS, PROBES, DOI, VERSION, PROJECT = (
        plan.reviewers,
        plan.probes,
        plan.doi,
        plan.version,
        plan.project,
    )
    for event in log["events"]:
        receipt = event["receipt"]
        check(re.fullmatch("[a-f0-9]{24}", receipt) and receipt not in server, "duplicate receipt")
        name = event["role"]
        check(name in REVIEWERS + PROBES, "unknown role")
        grant = local_grants[name]
        check(
            event["case"] == plan.case
            and event["scope"] == plan.scope
            and event["resource"] == plan.resource,
            "invalid scope",
        )
        check(
            log["grants"][name]["grant_id"] == grant["grant_id"] == event["grant_id"],
            "grant identity",
        )
        check(
            event["version"] == VERSION
            and event["generation"] == generation == grant["generation"],
            "version",
        )
        check(datetime.fromisoformat(event["utc"]).timestamp() < grant["expires"], "expired")
        check(event["doi"] == DOI and event["project"] == PROJECT and event["ok"], "paper scope")
        check(len(event["parts"]) == len(event["item_digests"]), "digest count")
        for k, h in zip(event["parts"], event["item_digests"], strict=True):
            check(
                k in source.allowed and source.locators[k]["text_sha256"] == h, "full text mismatch"
            )
        server[receipt] = event
    check(len({x["grant_id"] for x in local_grants.values()}) == len(local_grants), "shared grant")
    return server


def validate_hub(source, server, root, initial, extra):
    REVIEWERS = source.plan.reviewers
    events = {}
    staged = []
    known = set(initial) | set(extra)
    for role in REVIEWERS:
        files = root / role / (source.plan.case + "-locators")
        for path in sorted(files.glob("*.json")):
            data = load(path)
            check(
                data["role"] == role and isinstance(data["round"], int) and data["round"] >= 1,
                "mismatched role or round",
            )
            if data["prompt"] == "preflight":
                if data["stage"] != "shown":
                    validate_event(data, server[data["receipt"]], source)
                    known.add(data["receipt"])
                continue
            if data["stage"] == "shown":
                staged.append((path.stem.removeprefix("shown-"), data))
                continue
            ident = data["receipt"]
            check(
                ident == path.stem and ident not in events and ident not in known,
                "misplaced or duplicate event",
            )
            check(data["case"] == source.plan.case, "case mismatch")
            validate_event(data, server[ident], source)
            events[ident] = data
    returned = defaultdict(set)
    shown = defaultdict(set)
    packets = Counter()
    for data in events.values():
        if data["stage"] in ("reading", "extension"):
            returned[case_key(data)].update(data["parts"])
    for link, event in staged:
        key = case_key(event)
        check(
            case_key(events[link]) == key
            and events[link]["tool"] in ("fetch", "evidence", "search", "context"),
            "shown packet link",
        )
        for s, h in event["sha"].items():
            part = int(s)
            check(part in returned[key], "no matching retrieval")
            check(h == source.locators[part]["text_sha256"], "shown hash")
            check(event["ranges"][s] == source.locators[part]["char_range"], "wrong visible range")
            shown[key].add(part)
        packets[key] += 1
    for event in events.values():
        if event["stage"] == "pre_post":
            check(
                event["tool"] == "fetch"
                and len(event["parts"]) == 1
                and event["parts"][0] in shown[case_key(event)],
                "unseen reference",
            )
    unexplained = [
        {"receipt": x, "role": e["role"], "tool": e["tool"], "utc": e["utc"]}
        for x, e in server.items()
        if e["role"] in REVIEWERS and x not in known and x not in events
    ]
    groups = []
    for key in sorted({case_key(x) for x in events.values()}):
        group = [r for r in events.values() if case_key(r) == key]
        counts = Counter(r["tool"] for r in group)
        groups.append(
            {
                "role": key[0],
                "round": key[1],
                "prompt": key[2],
                "calls": len(group),
                "tools": dict(counts),
                "shown": sorted(shown[key]),
                "packets": packets[key],
                "pre_post": [r["parts"][0] for r in group if r["stage"] == "pre_post"],
            }
        )
    return events, {
        "matched": len(events),
        "nonreview_panel": len(known),
        "unmatched_server": unexplained,
        "shown_packets": len(staged),
        "groups": groups,
        "tools": dict(Counter(v["tool"] for v in events.values())),
        "by_role": dict(Counter(v["role"] for v in events.values())),
    }


def match_proofs(proofs, events, source):
    DOI, VERSION = source.plan.doi, source.plan.version
    links = []
    claimed = set()
    for proof in proofs:
        check(
            proof["case"] == source.plan.case
            and proof["doi"] == DOI
            and proof["version"] == VERSION,
            "paper id",
        )
        check(
            1 <= len(proof["sources"]) <= 20
            and len({s["part"] for s in proof["sources"]}) == len(proof["sources"]),
            "distinct parts",
        )
        for loc in proof["sources"]:
            event = events[loc["receipt"]]
            check(event["stage"] == "pre_post" and event["tool"] == "fetch", "wrong stage")
            check(
                case_key(proof) == case_key(event) and proof["generation"] == event["generation"],
                "role or generation mismatch",
            )
            check(loc["receipt"] not in claimed, "citation receipt reused")
            claimed.add(loc["receipt"])
            k = loc["part"]
            check(event["parts"] == [k], "incorrect fragment")
            for key, v in source.locators[k].items():
                check(loc[key] == v, "bad citation field: " + key)
            links.append(
                {**loc, "role": event["role"], "round": event["round"], "utc": event["utc"]}
            )
    return links


def stable(items):
    return sorted(json.dumps(v, sort_keys=True, ensure_ascii=False) for v in items)


def read_entries(root, case):
    return [
        json.loads(v)
        for v in (root / (case + "-requests.jsonl")).read_text(encoding="utf-8-sig").splitlines()
        if v.strip()
    ]


def verify(local, snap, trace, thread, source):
    by_receipt = {v["receipt"]: v for v in trace["server_receipts"]}
    plan = source.plan
    REVIEWERS = plan.reviewers
    case = plan.case
    requests = read_entries(local, case)
    events = {r["receipt"]: r for r in requests}
    check(
        len(requests) == len(events) and events.keys() == by_receipt.keys(),
        "aggregate scope mismatch",
    )
    for receipt, e in events.items():
        validate_event(e, by_receipt[receipt], source)
    proofs = load(local / (case + "-citations.json"))
    displays = load(local / (case + "-displays.json"))
    shown_by = defaultdict(list)
    for name in REVIEWERS:
        for p in (snap / name / (case + "-locators")).glob("shown-*.json"):
            v = load(p)
            if v["prompt"] == "preflight":
                continue
            link = p.stem.removeprefix("shown-")
            for k, h in v["sha"].items():
                check(
                    v["ranges"][k] == source.locators[int(k)]["char_range"]
                    and source.locators[int(k)]["text_sha256"] == h,
                    "display span",
                )
            shown_by[case_key(v)].append((events[link]["utc"], v))
    check(
        stable(displays) == stable([v for values in shown_by.values() for _, v in values]),
        "display mismatch",
    )
    check(
        stable(proofs) == stable([item["proof"] for rnd in thread for item in rnd["authors"]]),
        "released proof mismatch",
    )
    check(
        stable(match_proofs(proofs, events, source)) == stable(trace["links"]), "locator mismatch"
    )
    origins = defaultdict(set)
    submitted = []
    for rnd in thread:
        check({e["member"] for e in rnd["authors"]} == set(REVIEWERS), "wrong roster")
        release = datetime.fromisoformat(rnd["released_at"])
        for item in rnd["authors"]:
            p = item["proof"]
            submit = datetime.fromisoformat(item["submitted_at"])
            check(
                case_key(p) == (item["member"], rnd["round"], rnd["prompt"]), "receipt attribution"
            )
            tags = {int(x) for x in re.findall(r"\[E(\d+)\]", item["opinion"])}
            check(tags == {loc["part"] for loc in p["sources"]}, "opinion tags")
            for loc in p["sources"]:
                k = loc["part"]
                rec = events[loc["receipt"]]
                cited_at = datetime.fromisoformat(rec["utc"])
                check(
                    any(
                        str(k) in v["sha"] and datetime.fromisoformat(when) <= cited_at
                        for when, v in shown_by[case_key(p)]
                    ),
                    "citation predates display retrieval",
                )
                check(cited_at <= submit <= release, "invalid time ordering")
                origins[p["role"]].add(k)
            submitted.append(
                {
                    "role": p["role"],
                    "round": p["round"],
                    "parts": sorted(tags),
                    "submitted": item["submitted_at"],
                    "released": rnd["released_at"],
                }
            )
    ring = tuple(a["member"] for a in thread[0]["authors"])
    check(len(set(ring)) == len(ring) == len(REVIEWERS) and len(ring) >= 2, "rotation order")
    checks = []
    seen = set()
    for j, name in enumerate(ring):
        reviewer = ring[(j + 1) % len(ring)]
        for k in sorted(origins[name]):
            results = {}
            for op in ("fetch", "context"):
                matched = [
                    e
                    for e in requests
                    if e["role"] == reviewer
                    and e["stage"] == "crosscheck"
                    and e["tool"] == op
                    and e["params"].get("id") == source.locators[k]["fragment_id"]
                ]
                check(len(matched) == 1 and k in matched[0]["parts"], "independent request")
                x = matched[0]
                check(x["receipt"] not in seen, "duplicate verification")
                seen.add(x["receipt"])
                check(
                    x["item_digests"][x["parts"].index(k)] == source.locators[k]["text_sha256"],
                    "different excerpt",
                )
                results[op] = x["receipt"]
            checks.append({"citing_role": name, "verifier": reviewer, "part": k, **results})
    check(len(seen) == sum(v["stage"] == "crosscheck" for v in requests), "unused verification")
    return {
        "stage_counts": dict(Counter(v["stage"] for v in requests)),
        "calls_per_stage": {
            role: dict(Counter(v["stage"] for v in requests if v["role"] == role))
            for role in REVIEWERS
        },
        "per_round": dict(Counter(v["round"] for v in requests if v["stage"] != "crosscheck")),
        "cited_parts": dict(Counter(v["part"] for v in trace["links"])),
        "submissions": submitted,
        "independent": checks,
        "displayed": len(displays),
        "timing_valid": True,
        "receipts_verified": len(events),
    }


def replay(plan, log, grants, library, snap, other, hub=None, thread=None):
    """Compare operator records, each role's locators, and the original registered JSON."""
    source = Source(library, plan)
    try:
        generation = next(iter(grants.values()))["generation"]
        server = verify_log(log, source, generation, grants)
        preflight = {
            r["receipt"]
            for r in server.values()
            if r["role"] in plan.reviewers and r["tool"] == "status"
        }
        events, summary = validate_hub(source, server, snap, preflight, other)
        out = {
            "case": plan.case,
            "project": plan.project,
            "scope": plan.scope,
            "version": plan.version,
            "generation": generation,
            "doi": plan.doi,
            "as_of": log["time"],
            "qa": sum(v["role"] in plan.probes for v in server.values()),
            "total_server_receipts": len(server),
            **summary,
            "server_receipts": [
                {k: v for k, v in server[r].items() if k != "grant_id"}
                for r in sorted(events, key=lambda k: events[k]["utc"])
            ],
        }
        if hub is not None and thread is not None:
            from .review_mutations import corrupt_controls

            proofs = load(hub / (plan.case + "-citations.json"))
            table = load(thread)
            expected = {(name, row["round"]) for name in plan.reviewers for row in table}
            check(
                len(expected) == len(table) * len(plan.reviewers) == len(proofs)
                and {(r["role"], r["round"]) for r in proofs} == expected,
                "incomplete roster",
            )
            out["links"] = match_proofs(proofs, events, source)
            out["cross"] = verify(hub, snap, out, table, source)
            out["mutations_rejected"] = corrupt_controls(
                proofs, events, server, source, match_proofs, validate_event
            )
            unused = {v["receipt"] for v in events.values() if v["stage"] == "pre_post"} - {
                x["receipt"] for x in out["links"]
            }
            out["unsubmitted_fetches"] = sorted(unused)
            out["rounds"] = len(table)
            out["opinions"] = len(proofs)
        return out
    finally:
        source.close()


def main():
    parser = argparse.ArgumentParser(prog="powerlit-verify")
    for field in ("plan", "log", "panel_grants", "probe_grants", "library", "snapshot", "out"):
        parser.add_argument(
            "--" + field.replace("_", "-"), type=Path, required=field != "probe_grants"
        )
    parser.add_argument("--hub", type=Path)
    parser.add_argument("--thread", type=Path)
    parser.add_argument(
        "--preflight", type=Path, help="Optional registered setup calls not in the review"
    )
    args = parser.parse_args()
    if bool(args.hub) != bool(args.thread):
        parser.error("provide --hub and --thread together")
    plan = ReviewPlan.load(args.plan)
    other = load(args.preflight) if args.preflight else []
    grants = load(args.panel_grants) | (load(args.probe_grants) if args.probe_grants else {})
    if args.out.resolve().is_relative_to(args.library.resolve()):
        parser.error("source library is read-only")
    result = replay(
        plan, load(args.log), grants, args.library, args.snapshot, other, args.hub, args.thread
    )
    args.out.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf8")
    print(
        json.dumps(
            {
                k: v
                for k, v in result.items()
                if k not in ("groups", "server_receipts", "cross", "links")
            }
        )
    )
    if result["unmatched_server"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
