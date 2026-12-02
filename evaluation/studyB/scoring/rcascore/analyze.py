"""Arm rates and paired contrasts for ONE evaluation id (never pooled across executions)."""
from __future__ import annotations

from collections import Counter, defaultdict

from . import stats

ARMS = ["B0", "B1", "B2", "B3", "P"]
PRIMARY = [("B3", "B0"), ("B3", "P")]
SECONDARY = [("B3", "B1"), ("B3", "B2")]
STRATA = {"unseen_primary": lambda r: r["stratum"] == "unseen", "exposed_secondary": lambda r: r["stratum"] == "exposed",
          "all_descriptive": lambda r: True}


def _f(x, nd=4):
    return "" if x is None else (round(x, nd) if isinstance(x, float) else x)


def arm_rates(ep, endpoint="exact"):
    out = []
    for sname, sel in STRATA.items():
        for arm in ARMS:
            rs = [r for r in ep if r["arm"] == arm and sel(r)]
            N = len(rs)
            known = [r for r in rs if r[endpoint] is not None]
            x = sum(r[endpoint] for r in known)
            judged = [r for r in rs if r["endpoint_status"] == "judged"]
            xa = sum(r[endpoint] for r in judged)
            unresolved = N - len(known)
            w = stats.wilson(x, N)
            wk = stats.wilson(x, len(known))
            wa = stats.wilson(xa, len(judged))
            out.append({"stratum": sname, "arm": arm, "endpoint": endpoint, "planned_N": N,
                        "successes": x, "attainment_over_planned": _f(x / N if N else None),
                        "wilson_planned": [_f(v) for v in w] if w else None,
                        "known_evaluable_n": len(known), "known_evaluable_rate": _f(x / len(known) if known else None),
                        "wilson_known": [_f(v) for v in wk] if wk else None,
                        "answer_only_n": len(judged), "answer_only_rate": _f(xa / len(judged) if judged else None),
                        "wilson_answer_only": [_f(v) for v in wa] if wa else None,
                        "unresolved_n": unresolved, "best_bound": _f((x + unresolved) / N if N else None), "worst_bound": _f(x / N if N else None),
                        "status_counts": dict(Counter(r["endpoint_status"] for r in rs)),
                        "ordinal_counts": dict(Counter(r["ordinal"] for r in judged))})
    return out


def paired(ep, endpoint="exact"):
    by = defaultdict(dict)  # case -> arm -> row
    for r in ep:
        by[r["case_id"]][r["arm"]] = r
    present = {r["arm"] for r in ep}
    res = []
    for sname, sel in STRATA.items():
        cases = sorted(c for c, a in by.items() if any(sel(x) for x in a.values()))
        for tier, pairs in (("primary", PRIMARY), ("secondary_exploratory", SECONDARY)):
            for a, b in pairs:
                if a not in present or b not in present:
                    continue
                rows = [(c, (by[c].get(a) or {}).get(endpoint), (by[c].get(b) or {}).get(endpoint)) for c in cases]
                res.append({"stratum": sname, "tier": tier, "contrast": f"{a}_vs_{b}", "endpoint": endpoint,
                            "holm_p": None, **stats.contrast(rows)})
    if endpoint == "exact":  # Holm family of two, planned size kept even if one is untestable
        prim = {x["contrast"]: x for x in res if x["stratum"] == "unseen_primary" and x["tier"] == "primary"}
        planned = [f"{a}_vs_{b}" for a, b in PRIMARY]
        adj = stats.holm([prim[k]["mcnemar_p"] if k in prim else None for k in planned])
        for k, ap in zip(planned, adj):
            if k in prim:
                prim[k]["holm_p"] = ap
    return res
