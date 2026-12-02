"""A6 calibration on NON-STUDY anchors, in an isolated directory. Never touches study predictions."""
from __future__ import annotations

import random
from pathlib import Path

from . import contract, judge
from .journal import Journal
from .util import atomic_write, canon, load_json, sha256_bytes

CLASSES = (2, 1, 0)


def build(anchors: list, cfg: dict, root: Path, seed=20261128):
    slots, inputs = [], {}
    for a in sorted(anchors, key=lambda x: x["anchor_id"]):
        oid = sha256_bytes(f"cal:{seed}:{a['anchor_id']}".encode())[:16]
        sysm, user = contract.message_texts(a["prediction"], a["report"], a["reference"], cfg.get("input_policy", "prediction_plus_report"))
        inputs[oid] = {"system": sysm, "user": user}
        for k in range(1, 6):
            body = judge.build_body(cfg, sysm, user, k - 1)
            slots.append({"slot_id": f"{oid}-{k}", "opaque_id": oid, "call_index": k, "seed": k - 1, "request_hash": judge.request_hash(body)})
    random.Random(seed).shuffle(slots)
    for i, s in enumerate(slots):
        s["ord"] = i
    (root / "inputs").mkdir(parents=True, exist_ok=True)
    for oid, inp in inputs.items():
        p = root / "inputs" / f"{oid}.json"
        if not p.exists():
            atomic_write(p, canon(inp))
    return slots


def report(anchors: list, labels_by_oid: dict, planned_anchor_n=30, seed=20261128):
    """Quality flags exactly as A6 (engineering flags, not clinical thresholds)."""
    rows, per_class = [], {c: {"planned": 0, "agree": 0} for c in CLASSES}
    calls_valid = calls_total = scorable = agree_all = 0
    pair_ag = pair_tot = 0
    conf = {(e, m): 0 for e in CLASSES for m in (0, 1, 2, "NA")}
    for a in sorted(anchors, key=lambda x: x["anchor_id"]):
        oid = sha256_bytes(f"cal:{seed}:{a['anchor_id']}".encode())[:16]
        lab = [labels_by_oid.get(oid, {}).get(k) for k in range(1, 6)]
        ag = contract.aggregate(lab)
        pa, pt = contract.pair_agreement(lab)
        pair_ag += pa
        pair_tot += pt
        calls_total += 5
        calls_valid += ag["valid_n"]
        scorable += ag["scorable"]
        m = ag["median"] if ag["scorable"] else "NA"
        conf[(a["expected"], m)] += 1
        ok = ag["scorable"] and ag["median"] == a["expected"]
        agree_all += ok
        per_class[a["expected"]]["planned"] += 1
        per_class[a["expected"]]["agree"] += ok
        rows.append({"anchor_id": a["anchor_id"], "expected": a["expected"], "labels": lab, **ag})
    n = len(anchors)
    flags = []
    if n < planned_anchor_n:
        flags.append(f"fewer_than_30_defensible_anchors ({n})")
    if calls_total and calls_valid / calls_total < 0.8:
        flags.append(f"valid_call_coverage_below_80pct ({calls_valid}/{calls_total})")
    if n and scorable / n < 0.8:
        flags.append(f"scorable_aggregates_below_80pct ({scorable}/{n})")
    if n and agree_all / n < 0.8:
        flags.append(f"aggregate_agreement_below_80pct ({agree_all}/{n}, unscorable counted as disagreement)")
    for c in CLASSES:
        if per_class[c]["agree"] < 7:
            flags.append(f"class_{c}_agreement_below_7_of_10 ({per_class[c]['agree']}/{per_class[c]['planned']})")
    return {"anchors": n, "calls_valid": calls_valid, "calls_total": calls_total, "scorable_aggregates": scorable,
            "aggregate_agreement": f"{agree_all}/{n}", "per_class_agreement": per_class,
            "pairwise_inter_call_agreement": f"{pair_ag}/{pair_tot}",
            "confusion_expected_vs_median": {f"{e}->{m}": v for (e, m), v in conf.items() if v},
            "weak_calibration": bool(flags), "triggered_conditions": flags,
            "note": "engineering quality flags on nonclinical anchors; not clinical validation", "rows": rows}


def overlap_with_references(anchors, references: dict):
    """Mechanical disjointness check: returns anchor ids whose prediction/reference text equals or contains/is contained
    in any study reference diagnosis (case-insensitive). Never returns reference text."""
    refs = [r.strip().lower() for r in references.values() if r.strip()]
    flagged = []
    for a in anchors:
        for field in ("prediction", "reference"):
            t = a[field].strip().lower()
            if any(t == r or (len(t) > 4 and t in r) or (len(r) > 4 and r in t) for r in refs):
                flagged.append((a["anchor_id"], field))
                break
    return flagged
