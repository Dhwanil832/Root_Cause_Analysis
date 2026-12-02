"""Statistics exactly as EVAL v2.0 §14.3 (unchanged by v2.1). Pure standard library."""
from __future__ import annotations

import math
import random

Z = 1.95996398454


def wilson(x: int, n: int):
    if n == 0:
        return None
    p = x / n
    c = (p + Z * Z / (2 * n)) / (1 + Z * Z / n)
    h = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / (1 + Z * Z / n)
    lo, hi = max(0.0, c - h), min(1.0, c + h)
    # at x=0 / x=n the interval endpoint is exactly 0 / 1 (removes floating residue)
    return (0.0 if x == 0 else lo), (1.0 if x == n else hi)


def mcnemar_exact(n10: int, n01: int):
    d = n10 + n01
    if d == 0:
        return 1.0
    k = min(n10, n01)
    cdf = sum(math.comb(d, i) for i in range(k + 1)) / 2 ** d
    return min(1.0, 2 * cdf)


def holm(pvals):
    """pvals: list of float|None for the planned family. None = untestable: treated as 1 for adjustment only.
    Returns adjusted list (None stays None)."""
    m = len(pvals)
    eff = [1.0 if p is None else p for p in pvals]
    order = sorted(range(m), key=lambda i: eff[i])
    adj = [None] * m
    run = 0.0
    for rank, i in enumerate(order):
        v = min(1.0, (m - rank) * eff[i])
        run = max(run, v)
        adj[i] = run
    return [None if pvals[i] is None else adj[i] for i in range(m)]


def quantile_linear(sorted_vals, q):
    n = len(sorted_vals)
    pos = (n - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def bootstrap_rd(pairs, draws=10000, seed=20261128):
    """pairs: list of (case_id, b3_success, comparator_success) sorted by case id; whole-row resampling."""
    pairs = sorted(pairs, key=lambda r: r[0])
    n = len(pairs)
    if n == 0:
        return None
    d = [int(a) - int(b) for _, a, b in pairs]
    rng = random.Random(seed)
    stats = []
    for _ in range(draws):
        s = 0
        for _ in range(n):
            s += d[rng.randrange(n)]
        stats.append(s / n)
    stats.sort()
    return quantile_linear(stats, 0.025), quantile_linear(stats, 0.975)


def contrast(rows):
    """rows: list of (case_id, a, b) where a,b are 1/0/None (None = unresolved/ineligible).
    Returns paired counts, RD, exact McNemar p and the missing-pair bounds over planned N=len(rows)."""
    inc = [(c, a, b) for c, a, b in rows if a is not None and b is not None]
    n11 = sum(1 for _, a, b in inc if a and b)
    n10 = sum(1 for _, a, b in inc if a and not b)
    n01 = sum(1 for _, a, b in inc if (not a) and b)
    n00 = sum(1 for _, a, b in inc if (not a) and (not b))
    n = len(inc)
    lo = hi = 0
    for _, a, b in rows:
        amin, amax = (a, a) if a is not None else (0, 1)
        bmin, bmax = (b, b) if b is not None else (0, 1)
        lo += amin - bmax
        hi += amax - bmin
    N = len(rows)
    return {
        "planned_n": N, "paired_n": n, "excluded_unresolved": N - n,
        "n11": n11, "n10": n10, "n01": n01, "n00": n00,
        "risk_difference": ((n10 - n01) / n) if n else None,
        "mcnemar_p": mcnemar_exact(n10, n01) if n else None,
        "bootstrap_ci": bootstrap_rd(inc) if n else None,
        "rd_bound_worst": lo / N if N else None, "rd_bound_best": hi / N if N else None,
    }
