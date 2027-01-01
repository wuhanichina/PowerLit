"""Offline exercise for webhook.md. No network, credentials, or persistent writes."""
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class State:
    revision: str
    parent: str
    lane: str
    number: int
    phase: str
    goal_hash: str
    base: str
    candidate: str = ""


def route(old, new, tip, seen, *, allow_next=False):
    # Synthetic states stand in for records independently read from trusted Git.
    if new != tip or new.parent != old.revision or new.lane != old.lane:
        return None
    if (old.phase, new.phase) == ("building", "review"):
        if (new.number != old.number or new.base != old.base
                or new.goal_hash != old.goal_hash or not new.candidate):
            return None
        role = "02"
    elif (old.phase, new.phase) == ("judged", "ready"):
        if (not allow_next or new.number != old.number + 1 or not new.goal_hash
                or not old.candidate or new.base != old.candidate or new.candidate):
            return None
        role = "01"
    else:
        return None
    key = (new.lane, new.revision)
    if key in seen:
        return None
    seen.add(key)
    return role


def claim(tip, expected, role, revision):
    # A real service must use a conditional remote write for this transition.
    stage = {("01", "ready"): "building", ("02", "review"): "checking"}
    if tip != expected or (role, tip.phase) not in stage:
        return None
    return replace(tip, revision=revision, parent=tip.revision, phase=stage[role, tip.phase])


def check(label, ok):
    if not ok:
        raise RuntimeError(label)
    print("PASS", label)


def run():
    seen = set()
    a = State("a", "", "app", 1, "building", "hash-1", "start")
    b = replace(a, revision="b", parent="a", phase="review", candidate="v1")
    check("cross-lane", route(a, replace(b, lane="other"), replace(b, lane="other"), seen) is None)
    check("wrong parent", route(replace(a, revision="x"), b, b, seen) is None)
    check("goal changed", route(replace(a, goal_hash="x"), b, b, seen) is None)
    check("handoff to reviewer", route(a, b, b, seen) == "02")
    check("redelivery", route(a, b, b, seen) is None)
    check("wrong role", claim(b, b, "01", "x") is None)
    c = claim(b, b, "02", "c")
    check("claim receipt", c and c.parent == b.revision and c.phase == "checking")
    check("second claimant loses", claim(c, b, "02", "x") is None)
    check("stale signal after restart", route(a, b, c, set()) is None)
    d = replace(c, revision="d", parent="c", phase="judged")
    check("preliminary judgment", route(c, d, d, seen) is None)
    e = State("e", "d", "app", 2, "ready", "hash-2", "v1")
    check("no approval to continue", route(d, e, e, seen) is None)
    for phase in ("paused", "blocked", "done"):
        stopped = replace(e, phase=phase)
        check(phase, route(d, stopped, stopped, seen, allow_next=True) is None)
    check("handoff to developer", route(d, e, e, seen, allow_next=True) == "01")
    f = claim(e, e, "01", "f")
    check("next round", f and f.parent == e.revision and f.phase == "building" and len(seen) == 2)


if __name__ == "__main__":
    run()
