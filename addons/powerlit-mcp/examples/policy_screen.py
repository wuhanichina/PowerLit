"""Compare discrete policy scenarios from the public Table 2 of Beath et al. (2024).
https://doi.org/10.1038/s41467-024-48450-7 (CC BY 4.0). Reliability in percentage points.
The screening thresholds are illustrative and are not part of the original study.
"""

SCENARIOS = ("Ref_central", "Rel_Penalty_0.5", "Ctax_median")


def assess(rows, tier, reliability=None, emissions=None):
    # Reliability is expressed in percentage points throughout, never in population shares.
    floor = 78 if reliability is None else reliability
    cap = {"3": 100, "4": 180}[tier] if emissions is None else emissions
    selected = {k: rows[k] for k in SCENARIOS}
    base = selected[SCENARIOS[0]]
    changes = {k: [v - b for v, b in zip(row, base, strict=True)] for k, row in selected.items()}
    feasible = [k for k, (_, e, r) in selected.items() if r >= floor and e <= cap]
    lower = [(max(0, floor - r), k) for k, (_, e, r) in selected.items() if e <= cap]
    raise_cap = [(max(0, e - cap), k) for k, (_, e, r) in selected.items() if r >= floor]

    def best(options):
        if not options:
            return None
        level = min(cost for cost, _ in options)
        return {"amount": level, "scenarios": [k for cost, k in options if cost == level]}

    return {
        "minimum_reliability_pct": floor,
        "emissions_cap_mt": cap,
        "feasible": feasible,
        "deltas": changes,
        "relax_reliability_pp": best(lower),
        "relax_emissions_mt": best(raise_cap),
    }
