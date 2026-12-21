"""Negative controls operate only on in-memory copies of completed evidence records."""

from copy import deepcopy

from .review_source import check


def corrupt_controls(proofs, events, server, source, match_proofs, validate_event):
    baseline = match_proofs(proofs, events, source)
    check(len(baseline) >= 1, "missing citation base")
    rejected = []

    def reject(name, func):
        try:
            func()
        except (KeyError, IndexError, ValueError, TypeError):
            rejected.append(name)
            return
        raise RuntimeError("altered record accepted: " + name)

    for key, bad in [
        ("doi", "10.0000/wrong"),
        ("version", "0" * 64),
        ("generation", "0" * 32),
        ("role", "test-actor"),
        ("round", 0),
        ("prompt", "another-question"),
    ]:
        sample = deepcopy(proofs[0])
        sample[key] = bad
        reject(key, lambda sample=sample: match_proofs([sample], events, source))
    for key, bad in [
        ("page", -1),
        ("paragraph", 999),
        ("char_range", [1, 2]),
        ("part", 0),
        ("fragment_id", "0" * 64 + ".6"),
        ("section", "References"),
        ("text_sha256", "a" * 64),
        ("receipt", "z" * 24),
    ]:
        sample = deepcopy(proofs[0])
        sample["sources"][0][key] = bad
        reject(key, lambda sample=sample: match_proofs([sample], events, source))
    reject("repeat_receipt", lambda: match_proofs([proofs[0], proofs[0]], events, source))
    sample = deepcopy(next(v for v in events.values() if v["tool"] in ("search", "evidence")))
    raw = server[sample["receipt"]]
    sample["params"]["query"] = "unrelated"
    reject("substituted_query", lambda: validate_event(sample, raw, source))
    sample = deepcopy(next(v for v in events.values() if v["tool"] in ("search", "evidence")))
    raw = server[sample["receipt"]]
    sample["params"]["limit"] = 999
    reject("substituted_limit", lambda: validate_event(sample, raw, source))
    sample = deepcopy(next(v for v in events.values() if v["tool"] == "context"))
    raw = server[sample["receipt"]]
    sample["params"]["radius"] = 99
    reject("substituted_radius", lambda: validate_event(sample, raw, source))
    return rejected
