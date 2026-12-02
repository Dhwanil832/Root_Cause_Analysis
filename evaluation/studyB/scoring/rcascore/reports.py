"""Report generators (EVAL v2.1 §16, A10). Everything is recomputed from endpoint rows, judge records and extraction rows;
nothing is typed by hand. All files are restricted (case IDs tied to grades). Per execution; never pooled."""
from __future__ import annotations

import csv
import io
import json
import random
from collections import Counter, defaultdict

from . import analyze as A, stats
from .util import atomic_write


def _csv(rows, fields):
    b = io.StringIO()
    w = csv.DictWriter(b, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({k: (json.dumps(v) if isinstance(v, (list, dict, tuple)) else v) for k, v in r.items()})
    return b.getvalue()


def cohort_strata(ep):
    c = defaultdict(set)
    for r in ep:
        c[r["stratum"]].add(r["case_id"])
    return [{"stratum": k, "cases": len(v)} for k, v in sorted(c.items())] + [{"stratum": "all", "cases": len({r['case_id'] for r in ep})}]


def attempt_flow(ep):
    out = []
    for arm in A.ARMS:
        rs = [r for r in ep if r["arm"] == arm]
        if not rs:
            continue
        row = {"arm": arm, "planned": len(rs), "attempted": sum(r["native_status"] != "not_attempted" for r in rs)}
        for k, v in Counter(r["native_status"] for r in rs).items():
            row[f"native_{k}"] = v
        for k, v in Counter(r["endpoint_status"] for r in rs).items():
            row[f"endpoint_{k}"] = v
        row["abstention_flag"] = sum(bool(r["abstention_flag"]) for r in rs)
        row["runtime_failure_flag"] = sum(bool(r.get("runtime_failure_flag")) for r in rs)
        out.append(row)
    return out


def paired_cells(ep):
    by = defaultdict(dict)
    for r in ep:
        by[r["case_id"]][r["arm"]] = r
    out = []
    for tier, pairs in (("primary", A.PRIMARY), ("secondary_exploratory", A.SECONDARY)):
        for a, b in pairs:
            for c in sorted(by):
                ra, rb = by[c].get(a), by[c].get(b)
                if not ra or not rb:
                    continue
                inc = ra["exact"] is not None and rb["exact"] is not None
                reason = "" if inc else "unresolved_or_ineligible:" + "/".join(f"{x['arm']}={x['endpoint_status']}" for x in (ra, rb) if x["exact"] is None)
                out.append({"case_id": c, "stratum": ra["stratum"], "tier": tier, "contrast": f"{a}_vs_{b}", "status_a": ra["endpoint_status"],
                            "status_b": rb["endpoint_status"], "exact_a": ra["exact"], "exact_b": rb["exact"], "included": inc, "exclusion_reason": reason})
    return out


def p_schema_contribution(ep):
    """Mechanical explanation only: how many P failure cells enter each 2x2 category of B3 vs P (primary stratum)."""
    by = defaultdict(dict)
    for r in ep:
        by[r["case_id"]][r["arm"]] = r
    cnt = Counter()
    for c, arms in by.items():
        b3, p = arms.get("B3"), arms.get("P")
        if not b3 or not p or arms["B3"]["stratum"] != "unseen" or b3["exact"] is None or p["exact"] is None:
            continue
        cell = f"{'B3+' if b3['exact'] else 'B3-'}/{'P+' if p['exact'] else 'P-'}"
        cnt[(cell, "P_known_failure_no_prediction" if p["endpoint_status"] == "no_assessable_prediction_known_failure" else "P_judged")] += 1
    return [{"cell": k[0], "p_cause": k[1], "n": v} for k, v in sorted(cnt.items())]


def matched_both_answered(ep):
    """Descriptive sensitivity only (no p-value): cases where both arms produced a judged answer."""
    out = []
    by = defaultdict(dict)
    for r in ep:
        by[r["case_id"]][r["arm"]] = r
    for a, b in A.PRIMARY + A.SECONDARY:
        both = [c for c, arms in by.items() if arms.get(a, {}).get("endpoint_status") == "judged" and arms.get(b, {}).get("endpoint_status") == "judged"]
        n10 = sum(1 for c in both if by[c][a]["exact"] and not by[c][b]["exact"])
        n01 = sum(1 for c in both if not by[c][a]["exact"] and by[c][b]["exact"])
        planned = len(by)
        out.append({"contrast": f"{a}_vs_{b}", "cases_both_judged": len(both), "of_planned_cases": planned,
                    "coverage": round(len(both) / planned, 4) if planned else None, "n10": n10, "n01": n01,
                    "note": "descriptive; selection by answer coverage; not a substitute for the primary test"})
    return out


def judge_disagreements(aggs, omap):
    return "".join(json.dumps({"opaque_id": o, "run_id": omap.get(o), **{k: v for k, v in g.items() if k != "scorable"}}, sort_keys=True) + "\n"
                   for o, g in sorted(aggs.items()) if g.get("disagreement") or g["invalid_n"])


def review_sample(case_ids_unseen, case_ids_exposed, seed=20261128):
    """Seeded sample, sorted IDs, dedicated Random(seed): 20 unseen + 4 exposed, persisted before outcomes (v2.0 §14.2)."""
    u = random.Random(seed).sample(sorted(case_ids_unseen), min(20, len(case_ids_unseen)))
    e = random.Random(seed).sample(sorted(case_ids_exposed), min(4, len(case_ids_exposed)))
    return [{"case_id": c, "stratum": "unseen", "reviewer_status": "unavailable (no clinician; judge-only provisional)"} for c in sorted(u)] + \
           [{"case_id": c, "stratum": "exposed", "reviewer_status": "unavailable (no clinician; judge-only provisional)"} for c in sorted(e)]


def _fmt(x):
    return "" if x is None else (f"{x:.3f}" if isinstance(x, float) else str(x))


def evaluation_report(res, ep, lock, cal=None):
    L = [f"# Evaluation report — {res['evaluation_id']} ({res['designation']})", "",
         f"Backbone: `{res['backbone']}`. Judge: `{lock['judge']['model']}` digest `{lock['judge']['model_digest'][:12]}…`. "
         f"Label: **{res['label']}**. Not clinically validated; no thesis conclusions. Never pooled with the other execution.", "",
         "## Arm rates (exact match, ordinal 2)", "", "| stratum | arm | planned N | successes | attainment/planned (Wilson) | known-evaluable | answer-only | unresolved | bounds worst–best |", "|---|---|---|---|---|---|---|---|---|"]
    for r in res["arm_rates_exact"]:
        w = r["wilson_planned"]
        L.append(f"| {r['stratum']} | {r['arm']} | {r['planned_N']} | {r['successes']} | {_fmt(r['attainment_over_planned'])} ({_fmt(w[0]) if w else ''}–{_fmt(w[1]) if w else ''}) | "
                 f"{r['known_evaluable_n']} ({_fmt(r['known_evaluable_rate'])}) | {r['answer_only_n']} ({_fmt(r['answer_only_rate'])}) | {r['unresolved_n']} | {_fmt(r['worst_bound'])}–{_fmt(r['best_bound'])} |")
    L += ["", "## Paired contrasts (exact match)", "", "| stratum | tier | contrast | paired n | excluded | n11 | n10 | n01 | n00 | RD | bootstrap 95% | McNemar p | Holm p | RD bounds |", "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in res["paired_exact"]:
        ci = r["bootstrap_ci"]
        L.append(f"| {r['stratum']} | {r['tier']} | {r['contrast']} | {r['paired_n']}/{r['planned_n']} | {r['excluded_unresolved']} | {r['n11']} | {r['n10']} | {r['n01']} | {r['n00']} | "
                 f"{_fmt(r['risk_difference'])} | {(_fmt(ci[0]) + ' to ' + _fmt(ci[1])) if ci else ''} | {_fmt(r['mcnemar_p'])} | {_fmt(r['holm_p'])} | {_fmt(r['rd_bound_worst'])} to {_fmt(r['rd_bound_best'])} |")
    L += ["", "Primary inference is the `unseen_primary` rows for B3_vs_B0 and B3_vs_P only (Holm family of two). All other rows are secondary, exploratory or descriptive. "
          + ("This is the supplemental backbone execution: its p-values are supplemental and carry the P comparator compatibility limitation." if res["designation"] != "primary" else ""), "",
          "## P failure contribution to B3 vs P cells (mechanical)", "", "| cell | P cause | n |", "|---|---|---|"]
    L += [f"| {r['cell']} | {r['p_cause']} | {r['n']} |" for r in p_schema_contribution(ep)]
    L += ["", "## Calibration", "", (f"Weak calibration flag: **{cal['weak_calibration']}**; conditions: {cal['triggered_conditions'] or 'none'}; aggregate agreement {cal['aggregate_agreement']}; valid calls {cal['calls_valid']}/{cal['calls_total']}." if cal else "Calibration report not supplied."),
          "", "## Limitations (standing)", "", "- Judge-only provisional benchmark scoring; no clinical reviewer; calibration is on nonclinical terminology anchors.",
          "- Single-case judging is an adaptation of upstream's 5-case groups; judge model differs from upstream's; see the lock's upstream_differences.",
          "- Case repeats across backbones are not independent subjects; no pooling; no cross-backbone contrast.", ""]
    return "\n".join(L)


def write_all(out_dir, res, ep, rows, aggs, omap, lock, cal):
    out_dir.mkdir(parents=True, exist_ok=True)
    exp = [x for x in res["paired_exact"] if x["tier"] == "primary"]
    sec = [x for x in res["paired_exact"] if x["tier"] != "primary"]
    pf = ["stratum", "tier", "contrast", "planned_n", "paired_n", "excluded_unresolved", "n11", "n10", "n01", "n00", "risk_difference", "bootstrap_ci", "mcnemar_p", "holm_p", "rd_bound_worst", "rd_bound_best"]
    files = {
        "cohort_strata.csv": _csv(cohort_strata(ep), ["stratum", "cases"]),
        "attempt_flow.csv": _csv(attempt_flow(ep), sorted({k for r in attempt_flow(ep) for k in r}, key=lambda k: (k not in ("arm", "planned", "attempted"), k))),
        "arm_rates.csv": _csv(res["arm_rates_exact"] + res["arm_rates_relevant"], ["stratum", "arm", "endpoint", "planned_N", "successes", "attainment_over_planned", "wilson_planned", "known_evaluable_n", "known_evaluable_rate", "wilson_known", "answer_only_n", "answer_only_rate", "wilson_answer_only", "unresolved_n", "worst_bound", "best_bound", "status_counts", "ordinal_counts"]),
        "primary_tests.csv": _csv(exp, pf), "secondary_tests.csv": _csv(sec + res["paired_relevant_exploratory"], pf + ["endpoint"]),
        "paired_cells.csv": _csv(paired_cells(ep), ["case_id", "stratum", "tier", "contrast", "status_a", "status_b", "exact_a", "exact_b", "included", "exclusion_reason"]),
        "missingness_sensitivity.csv": _csv([{"stratum": r["stratum"], "arm": r["arm"], "planned_N": r["planned_N"], "worst_bound": r["worst_bound"], "best_bound": r["best_bound"], "unresolved_n": r["unresolved_n"]} for r in res["arm_rates_exact"]]
                                            + [{"stratum": r["stratum"], "arm": r["contrast"], "planned_N": r["planned_n"], "worst_bound": r["rd_bound_worst"], "best_bound": r["rd_bound_best"], "unresolved_n": r["excluded_unresolved"]} for r in res["paired_exact"]],
                                            ["stratum", "arm", "planned_N", "worst_bound", "best_bound", "unresolved_n"]),
        "matched_both_answered_descriptive.csv": _csv(matched_both_answered(ep), ["contrast", "cases_both_judged", "of_planned_cases", "coverage", "n10", "n01", "note"]),
        "judge_disagreements.jsonl": judge_disagreements(aggs, omap),
        "evaluation_report.md": evaluation_report(res, ep, lock, cal),
    }
    unseen = {r["case_id"] for r in ep if r["stratum"] == "unseen"}
    expo = {r["case_id"] for r in ep if r["stratum"] == "exposed"}
    files["review_sample.csv"] = _csv(review_sample(unseen, expo), ["case_id", "stratum", "reviewer_status"])
    for name, text in files.items():
        atomic_write(out_dir / name, text)
    return sorted(files)


def side_by_side(results: list):
    """Two executions next to each other, NO pooled statistics, no new cross-backbone contrast."""
    L = ["# Side-by-side summary (descriptive; executions are NOT pooled; no cross-backbone test)", ""]
    for res in results:
        L.append(f"## {res['evaluation_id']} — {res['designation']} — {res['backbone']}")
        for r in res["arm_rates_exact"]:
            if r["stratum"] == "unseen_primary":
                L.append(f"- {r['arm']}: {r['successes']}/{r['planned_N']} exact (attainment over planned N); answer-only {r['answer_only_n']} judged; unresolved {r['unresolved_n']}")
        L.append("")
    L.append("Limitations: different backbone builds/runtimes, a comparator schema-compatibility limitation on the supplemental backbone, same 138 cases (not independent), judge-only provisional scoring.")
    return "\n".join(L) + "\n"


def weighted_kappa(pairs, k=3):
    """Linear-weighted Cohen's kappa for ordinal labels 0..k-1. pairs: [(a, b)]. Returns None if undefined (no variation)."""
    n = len(pairs)
    if n == 0:
        return None
    obs = [[0] * k for _ in range(k)]
    for a, b in pairs:
        obs[a][b] += 1
    ra = [sum(obs[i]) for i in range(k)]
    cb = [sum(obs[i][j] for i in range(k)) for j in range(k)]
    w = lambda i, j: abs(i - j) / (k - 1)
    d_obs = sum(w(i, j) * obs[i][j] for i in range(k) for j in range(k)) / n
    d_exp = sum(w(i, j) * ra[i] * cb[j] for i in range(k) for j in range(k)) / (n * n)
    return None if d_exp == 0 else 1 - d_obs / d_exp


def review_items(rows_by_eval, references, sample_ids, seed=20261128):
    """Blinded nonclinical review items. rows_by_eval: {evaluation_id: extraction rows}. One reviewer file per evaluation id;
    shows exactly what the judge sees (prediction + ', ' + report, and the reference). No arm, backbone, status or judge label."""
    from . import contract
    out = {}
    for ev, rows in rows_by_eval.items():
        items, key = [], {}
        elig = sorted((r for r in rows if r["case_id"] in sample_ids and r["endpoint_class"] == "assessable"), key=lambda r: r["run_id"])
        order = list(range(len(elig)))
        random.Random(f"{seed}:{ev}:review").shuffle(order)
        for n, i in enumerate(order, 1):
            r = elig[i]
            iid = f"R{n:03d}"
            items.append({"item_id": iid, "student_answer": contract.student_text(r["answer"], r["report"]), "reference_diagnosis": references[r["case_id"]],
                          "reviewer_label_0_1_2": "", "ambiguous_Y_N": "", "note": ""})
            key[iid] = {"run_id": r["run_id"], "case_id": r["case_id"], "arm": r["arm"]}
        out[ev] = (items, key)
    return out
