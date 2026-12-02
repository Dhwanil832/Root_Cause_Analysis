"""Scoring CLI. Subcommands (phase order):
  preflight        no study predictions opened. Contract, digest, reference join, git-tracking checks.
  calibrate        non-study anchors only (isolated dir). Writes calibration report; never opens predictions.
  lock-draft       writes evaluation_lock.DRAFT.json per execution (hashes only).
  lock-approve     owner-only: needs OWNER_APPROVED_LOCK=<draft sha256>. Writes evaluation_lock.json once.
  prepare-judging  requires an approved lock. First step that opens predictions: extraction + sealed schedule.
  judge            runs the sealed schedule (resumable). Requires approved lock + schedule seal.
  analyze          aggregates, endpoint status, arm rates, paired tests (per execution, never pooled).
  status           counts/timing only.
All paths come from a private config (see config.example.json); nothing here names a company or plant.
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import analyze as A, calibration as CAL, contract, extract as X, judge as J, reports as RP, transfer as TR
from .journal import Journal
from .util import atomic_write, canon, load_json, sha256_bytes, sha256_file, utc_now, write_once

PKG = Path(__file__).resolve().parent
VERSION = "v2.1"


def code_hashes():
    files = sorted(glob.glob(str(PKG / "*.py")) + [str(PKG / "official_system_prompt.txt")])
    return {Path(f).name: sha256_file(f) for f in files}


def load_cfg(p):
    cfg = load_json(p)
    cfg["_path"] = str(p)
    return cfg


def eval_root(cfg, ex):
    return Path(cfg["scoring_root"]) / ex["evaluation_id"] / VERSION


def load_references(cfg):
    p = Path(cfg["source_csv"])
    if sha256_file(p) != cfg["source_csv_sha256"]:
        raise SystemExit("source CSV sha256 differs from the locked value")
    with open(p, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    refs = {f"DA-{r['id']}": r["Final Diagnosis"].strip() for r in rows}
    if len(refs) != len(rows) or len(refs) != cfg.get("expected_cases", 138) or not all(refs.values()):
        raise SystemExit("reference join failed: ids not unique/complete or empty reference")
    return refs


def exposed(cfg):
    return {f"DA-{i}" for i in cfg["exposed_ids"]}


def tracked_data_check(cfg):
    out = subprocess.run(["git", "-C", cfg["repo_root"], "ls-files", "rca_gos_eval", "rca_gos_scoring"], capture_output=True, text=True)
    return [l for l in out.stdout.splitlines() if l]


def require_lock(cfg, ex):
    lp = eval_root(cfg, ex) / "evaluation_lock.json"
    if not lp.exists():
        raise SystemExit(f"no approved evaluation lock at {lp}; run lock-draft, then the owner approves with lock-approve")
    lock = load_json(lp)
    if lock["code_hashes"] != code_hashes():
        raise SystemExit("scoring code differs from the code hashed in the approved lock; refusing")
    if lock["judge_config_sha256"] != sha256_bytes(canon(cfg["judge"]).encode()):
        raise SystemExit("judge config differs from the approved lock; refusing")
    return lock


UPSTREAM_DIFFS = [
    "judge model: upstream gpt-5.1 via an OpenAI-compatible HTTPS proxy; here local gemma4:31b-it-bf16 via Ollama /api/chat (owner-selected third family)",
    "group size: upstream judges up to 5 cases per call (group_size=5); here exactly one case per call, rendered as 'Group 1 (Cases 1 to 1)' / 'Case 1'",
    "calls: upstream makes one call per group; here exactly five independent fresh-context calls per assessable prediction, seeds 0-4, median of >=3 valid (lower middle of four)",
    "parser: upstream has none (prints the reply); here a strict parser (exactly one 'Case 1 ... score N' line, N in {0,1,2}), no salvage, invalid replies preserved",
    "max_tokens: upstream sets 8192 in the script but its transport function does not send max_tokens; here num_predict=8192 is sent (locked)",
    "temperature 1 identical to upstream; no top_p/other sampling options sent by upstream; here num_ctx and seed additionally set and locked",
    "message text: upstream strips system and user prompt (str.strip()); here the same strip is applied; the system prompt text is byte-identical",
    "input fields: prediction + ', ' + report, reference = answer, all stripped: identical to upstream; assessable only if prediction non-empty (upstream would send ', report' for an empty prediction; here no call is made and the cell is a known non-success)",
    "reference source: upstream CSV 'answer' column; here 'Final Diagnosis' of the pinned test_set.csv joined by DA-<id> (the patched paper code writes the same field)",
    "blinding: opaque randomized IDs and a fixed shuffled order; upstream groups cases in file order",
    "no explanation requests, rubric edits, hints or extra case facts were added",
]


def cmd_preflight(cfg, a):
    ok = True

    def chk(name, cond, detail=""):
        nonlocal ok
        ok &= bool(cond)
        print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail else ""))

    chk("official system prompt hash", sha256_file(PKG / "official_system_prompt.txt") == cfg["official_system_prompt_file_sha256"])
    up = Path(cfg.get("upstream_judge_py", ""))
    chk("upstream evaluate_Medical.py hash", up.exists() and sha256_file(up) == cfg["upstream_judge_sha256"], str(up))
    clone = cfg.get("upstream_clone_dir", "")
    head = subprocess.run(["git", "-C", clone, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    chk("paper-code clone is at the pinned upstream commit", head == cfg["upstream_commit"], head[:12])
    show = subprocess.run(["git", "-C", clone, "show", f"{cfg['upstream_commit']}:utils/public_function.py"], capture_output=True)
    chk("pristine upstream utils/public_function.py hash (git object at the pinned commit; the working copy is locally patched)",
        show.returncode == 0 and sha256_bytes(show.stdout) == cfg["upstream_public_function_sha256"])
    refs = load_references(cfg)
    chk("reference join (unique, complete)", len(refs) == cfg.get("expected_cases", 138), f"{len(refs)} ids; texts never printed")
    chk("exposed ids subset of cases", exposed(cfg) <= set(refs), f"{len(exposed(cfg))} exposed")
    try:
        m = J.check_model(cfg["judge"])
        chk("judge model served with the locked full digest", True, m["name"])
    except SystemExit as e:
        chk("judge model served with the locked full digest", False, str(e))
    tr = tracked_data_check(cfg)
    chk("no tracked files under rca_gos_eval/ or rca_gos_scoring/", not tr, f"{len(tr)} tracked")
    for ex in cfg["executions"]:
        st = Path(ex["study_dir"])
        chk(f"{ex['evaluation_id']}: ledger present", all((st / n).exists() for n in ("run_plan.csv", "attempts.csv", "protocol_lock.json")))
        plan, att = X.read_ledger(st)
        chk(f"{ex['evaluation_id']}: 690 planned, 690 attempted (unique)", len(plan) == 690 and len(att) == 690, f"{len(plan)}/{len(att)}")
        chk(f"{ex['evaluation_id']}: plan cases in reference set", {p["case_id"] for p in plan} <= set(refs))
    print("PREFLIGHT", "OK" if ok else "FAILED")
    return 0 if ok else 2


def cmd_calibrate(cfg, a):
    pool = load_json(cfg["anchors_path"])["pool"]
    refs = load_references(cfg)
    anchors, excluded = CAL.select_anchors(pool, refs)
    print(f"candidate pool {len(pool)}; excluded for overlap with study reference text (ids only): {excluded}")
    print("selected per class:", {c: sum(1 for x in anchors if x["expected"] == c) for c in CAL.CLASSES})
    croot = Path(cfg["scoring_root"]) / "calibration" / VERSION
    croot.mkdir(parents=True, exist_ok=True)
    sel_path = croot / "anchors_selected.json"
    if not sel_path.exists():
        atomic_write(sel_path, json.dumps({"pool_sha256": sha256_file(cfg["anchors_path"]), "excluded_overlap": excluded, "anchors": anchors}, indent=1, ensure_ascii=False))
    elif load_json(sel_path)["anchors"] != anchors:
        raise SystemExit("selected anchor set differs from the one already used in this calibration directory")
    J.check_model(cfg["judge"])
    root = Path(cfg["scoring_root"]) / "calibration" / VERSION
    jr = Journal(root)
    slots = CAL.build(anchors, cfg["judge"], root)
    jr.load_schedule(slots)
    print("reconcile:", jr.reconcile())
    J.run_slots(jr, cfg["judge"], root / "inputs", max_slots=150, workers=cfg["judge"].get("workers", 1))
    rep = CAL.report(anchors, jr.labels_by_opaque())
    path = root / "calibration_report.json"
    if not path.exists() or a.overwrite_report:
        atomic_write(path, json.dumps(rep, indent=1))
    print(json.dumps({k: v for k, v in rep.items() if k != "rows"}, indent=1))
    jr.close()
    return 0


def cmd_reparse_calibration(cfg, a):
    """Offline: re-parse the EXISTING raw calibration replies with the configured parser. No judge calls; original journal untouched."""
    import sqlite3
    from . import calibration as C2
    root = Path(cfg["scoring_root"]) / "calibration" / VERSION
    anchors = load_json(root / "anchors_selected.json")["anchors"]
    db = sqlite3.connect(f"file:{root / 'journal.sqlite'}?mode=ro", uri=True)
    labels = {}
    for oid, ci, raw in db.execute("select opaque_id, call_index, raw_path from slots where raw_path is not null"):
        env = json.loads((root / raw).read_bytes())
        lab, _ = contract.parse_reply((env.get("message") or {}).get("content", ""))
        labels.setdefault(oid, {})[ci] = lab
    rep = C2.report(anchors, labels)
    rep["parser"] = contract.PARSER
    out = root / f"calibration_report_{contract.PARSER}.json"
    write_once(out, json.dumps(rep, indent=1))
    print(json.dumps({k: v for k, v in rep.items() if k != "rows"}, indent=1))
    return 0


def cmd_lock_draft(cfg, a):
    cal = Path(cfg["scoring_root"]) / "calibration" / VERSION / "calibration_report.json"
    for ex in cfg["executions"]:
        st = Path(ex["study_dir"])
        lock = {
            "protocol": "RCA-GOS-EVAL-01 v2.1 evaluation lock (DRAFT until owner approves)", "evaluation_id": ex["evaluation_id"],
            "designation": ex["designation"], "backbone": ex["backbone"], "execution_dir": str(st),
            "drafted": utc_now(), "code_hashes": code_hashes(), "judge": cfg["judge"],
            "judge_config_sha256": sha256_bytes(canon(cfg["judge"]).encode()),
            "official_judge": {"upstream_commit": cfg["upstream_commit"], "evaluate_Medical_py_sha256": cfg["upstream_judge_sha256"],
                               "system_prompt_sha256": sha256_file(PKG / "official_system_prompt.txt"),
                               "input_policy": cfg["judge"].get("input_policy"), "group_size_adaptation": 1,
                               "parser": cfg["judge"].get("parser", "strict_v1"), "parser_note": "strict_v1: exactly one 'Case 1 ... score N' line; format_tolerant_v2 additionally accepts the label-only 'Case 1 - name: N' form; both reject multiple/out-of-range/ambiguous replies"},
            "upstream_differences": UPSTREAM_DIFFS,
            "upstream_transport_file": {"path": "utils/public_function.py (pristine git object at the pinned commit; the executed P-arm clone is locally patched by gos_local.patch)", "sha256": cfg.get("upstream_public_function_sha256")},
            "owner_decisions": {"input_policy": "prediction_plus_report (approved 2026-12-02 in chat)", "judge_settings_and_single_case_rendering": "approved 2026-12-02 in chat, subject to calibration", "parser": "format_tolerant_v2 approved 2026-12-02 in chat after calibration (strict_v1 result retained)", "gpt_oss_sensitivity_judge": "not_planned", "clinical_reviewer": "unavailable"},
            "reference": {"csv_sha256": cfg["source_csv_sha256"], "column": "Final Diagnosis", "join": "DA-<id> exact"},
            "calibration": {"anchors_pool_sha256": sha256_file(cfg["anchors_path"]),
                            "anchors_selected_sha256": (sha256_file(cal.parent / "anchors_selected.json") if (cal.parent / "anchors_selected.json").exists() else None),
                            "reports": {r.name: {"sha256": sha256_file(r), "weak_calibration": load_json(r)["weak_calibration"],
                                                 "triggered_conditions": load_json(r)["triggered_conditions"], "aggregate_agreement": load_json(r)["aggregate_agreement"],
                                                 "valid_calls": f"{load_json(r)['calls_valid']}/{load_json(r)['calls_total']}"}
                                        for r in sorted(cal.parent.glob("calibration_report*.json"))} if cal.parent.exists() else "NOT RUN",
                            "parser_locked": cfg["judge"].get("parser", "strict_v1"),
                            "note": "the original strict_v1 report (weak_calibration by valid-call coverage only) is retained; format_tolerant_v2 re-parses the same raw replies offline; owner disposition recorded in owner_decisions"},
            "splitter_validation": {"report_sha256_in_splitter_lock": load_json(Path(cfg["repo_root"]) / "evaluation/studyB/splitter/splitter_lock.json")["validation_report_sha256"],
                                    "note": "report file is private evaluator evidence; verified on the evaluator laptop by hash; hand-built comparison covered 12 fixtures"},
            "inputs": {n: sha256_file(st / n) for n in ("protocol_lock.json", "frozen_manifest.json", "run_plan.csv", "attempts.csv", "case_inventory.csv")},
            "exposed_ids": sorted(exposed(cfg)), "overrides_file_sha256": sha256_file(ex["overrides"]) if ex.get("overrides") and Path(ex["overrides"]).exists() else None,
            "schedule": {"seed": X.SEED, "slots_per_prediction": 5, "algorithm": "see rcascore.extract.build_schedule", "seeds_per_call": [0, 1, 2, 3, 4]},
            "budget": {"max_judge_slots": cfg["max_judge_slots_per_execution"]},
            "statistics": {"primary_stratum": "unseen_primary (126 after exposure audit)", "contrasts": ["B3_vs_B0", "B3_vs_P"], "holm_family": 2,
                           "bootstrap": {"draws": 10000, "seed": 20261128, "quantile": "linear"}, "pooling": "none"},
            "owner_approval": None,
        }
        root = eval_root(cfg, ex)
        root.mkdir(parents=True, exist_ok=True)
        s = json.dumps(lock, indent=1, sort_keys=True)
        atomic_write(root / "evaluation_lock.DRAFT.json", s)
        print(ex["evaluation_id"], "draft sha256", sha256_bytes(s.encode()))
    return 0


def cmd_lock_approve(cfg, a):
    for ex in cfg["executions"]:
        root = eval_root(cfg, ex)
        d = root / "evaluation_lock.DRAFT.json"
        h = sha256_file(d)
        if os.environ.get("OWNER_APPROVED_LOCK_" + ex["evaluation_id"].replace("-", "_").replace(".", "_")) != h:
            raise SystemExit(f"owner approval for {ex['evaluation_id']} missing: set the env var to the draft sha256 {h} after reviewing the draft")
        lock = load_json(d)
        lock["owner_approval"] = {"approved_draft_sha256": h, "approved_at": utc_now(), "method": "environment variable set by the owner"}
        write_once(root / "evaluation_lock.json", json.dumps(lock, indent=1, sort_keys=True))
        print("approved", ex["evaluation_id"])
    return 0


def cmd_prepare(cfg, a):
    refs = load_references(cfg)
    for ex in cfg["executions"]:
        require_lock(cfg, ex)
        root = eval_root(cfg, ex)
        if (root / "judge_schedule.csv").exists():
            print(ex["evaluation_id"], "schedule already sealed; skipping")
            continue
        rows = X.run_extraction(Path(ex["study_dir"]), exposed(cfg), root / "prediction_extraction.jsonl")
        ov = X.load_overrides(ex.get("overrides"))
        for r in rows:
            r["override"] = r["run_id"] in ov
        slots, inputs = X.build_schedule(rows, refs, cfg["judge"], ex["evaluation_id"])
        if len(slots) > cfg["max_judge_slots_per_execution"]:
            raise SystemExit("schedule exceeds the locked slot budget")
        for oid, inp in inputs.items():
            write_once(root / "sealed_judge" / "inputs" / f"{oid}.json", canon(inp))
        sched = "slot_id,opaque_id,call_index,seed,ord,request_hash\n" + "".join(
            f"{s['slot_id']},{s['opaque_id']},{s['call_index']},{s['seed']},{s['ord']},{s['request_hash']}\n" for s in slots)
        write_once(root / "judge_schedule.csv", sched)
        # private mapping opaque -> run (restricted)
        write_once(root / "sealed_judge" / "opaque_map.json", json.dumps({s["opaque_id"]: s["run_id"] for s in slots}, sort_keys=True))
        write_once(root / "schedule_seal.json", json.dumps({"sealed": utc_now(), "schedule_sha256": sha256_bytes(sched.encode()), "slots": len(slots),
                                                          "assessable_predictions": len(slots) // 5}, indent=1))
        print(ex["evaluation_id"], "sealed", len(slots), "slots")  # counts only
    return 0


def cmd_judge(cfg, a):
    J.check_model(cfg["judge"])
    ex = next(e for e in cfg["executions"] if e["evaluation_id"] == a.evaluation_id)
    require_lock(cfg, ex)
    root = eval_root(cfg, ex)
    seal = load_json(root / "schedule_seal.json")
    if sha256_file(root / "judge_schedule.csv") != seal["schedule_sha256"]:
        raise SystemExit("judge_schedule.csv differs from its seal")
    slots = [{"slot_id": r["slot_id"], "opaque_id": r["opaque_id"], "call_index": int(r["call_index"]), "seed": int(r["seed"]),
              "ord": int(r["ord"]), "request_hash": r["request_hash"]} for r in csv.DictReader(open(root / "judge_schedule.csv", encoding="utf-8"))]
    jr = Journal(root / "sealed_judge")
    jr.load_schedule(slots)
    print("reconcile:", jr.reconcile(), flush=True)
    t0 = time.time()
    J.run_slots(jr, cfg["judge"], root / "sealed_judge" / "inputs", cfg["max_judge_slots_per_execution"], workers=cfg["judge"].get("workers", 1),
                log=lambda m: (print(m, flush=True), atomic_write(root / "progress.json", json.dumps({"t": utc_now(), "counts": jr.counts(), "elapsed_s": round(time.time() - t0)}))))
    atomic_write(root / "progress.json", json.dumps({"t": utc_now(), "counts": jr.counts(), "finished": not jr.next_planned()}))
    print("counts", jr.counts())
    jr.close()
    return 0


def cmd_analyze(cfg, a):
    allres = []
    for ex in cfg["executions"]:
        root = eval_root(cfg, ex)
        require_lock(cfg, ex)
        rows = [json.loads(l) for l in open(root / "prediction_extraction.jsonl", encoding="utf-8")]
        omap = load_json(root / "sealed_judge" / "opaque_map.json")
        oid_of = {v: k for k, v in omap.items()}
        jr = Journal(root / "sealed_judge")
        labs = jr.labels_by_opaque()
        cols, exp = jr.export_rows()
        jr.close()
        aggs = {oid: contract.aggregate([labs[oid].get(k) for k in range(1, 6)]) for oid in labs}
        ov = X.load_overrides(ex.get("overrides"))
        ep = X.endpoint_rows(rows, aggs, ov, oid_of)
        out = root / "analysis_outputs"
        out.mkdir(exist_ok=True)

        def wcsv(name, fields, data):
            import io
            b = io.StringIO()
            w = csv.writer(b)
            w.writerow(fields)
            w.writerows(data)
            atomic_write(out / name, b.getvalue())

        wcsv("endpoint_status.csv", list(ep[0]), [list(r.values()) for r in ep])
        wcsv("judge_aggregates.csv", ["opaque_id", "valid_n", "invalid_n", "votes", "median", "scorable", "disagreement"],
             [[o, g["valid_n"], g["invalid_n"], json.dumps(g["votes"]), g["median"], g["scorable"], g["disagreement"]] for o, g in sorted(aggs.items())])
        wcsv("judge_calls.csv", cols, exp)
        res = {"evaluation_id": ex["evaluation_id"], "designation": ex["designation"], "backbone": ex["backbone"],
               "arm_rates_exact": A.arm_rates(ep, "exact"), "arm_rates_relevant": A.arm_rates(ep, "relevant"),
               "paired_exact": A.paired(ep, "exact"), "paired_relevant_exploratory": [dict(x, tier="exploratory_relevance") for x in A.paired(ep, "relevant")],
               "label": "provisional nonclinical benchmark scoring; supplemental" if ex["designation"] != "primary" else "provisional nonclinical benchmark scoring"}
        atomic_write(out / "results.json", json.dumps(res, indent=1, default=str))
        calp = Path(cfg["scoring_root"]) / "calibration" / VERSION / "calibration_report.json"
        written = RP.write_all(out, res, ep, rows, aggs, omap, load_json(root / "evaluation_lock.json"), load_json(calp) if calp.exists() else None)
        print(ex["evaluation_id"], "analysis + reports written to", out, f"({len(written)} files)")
        allres.append(res)
    if len(allres) > 1:
        atomic_write(Path(cfg["scoring_root"]) / "side_by_side_summary.md", RP.side_by_side(allres))
    return 0


def cmd_bundle(cfg, a):
    """Server side: package one execution's restricted scoring evidence (or the mechanical receipts) with a manifest."""
    if a.kind == "restricted":
        ex = next(e for e in cfg["executions"] if e["evaluation_id"] == a.evaluation_id)
        base = eval_root(cfg, ex)
        rels = [str(p.relative_to(base)) for p in base.rglob("*") if p.is_file() and not p.name.endswith((".sqlite-wal", ".sqlite-shm", ".lock", ".tmp"))]
    else:
        base = Path(cfg["scoring_root"]) / "_receipts"
        rels = [str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()]
    res = TR.bundle(base, rels, Path(a.out), a.kind, {"evaluation_id": getattr(a, "evaluation_id", None), "version": VERSION})
    print(json.dumps(res, indent=1))
    print("Send the archive by approved secure means and the two digests above by a SEPARATE channel.")
    return 0


def cmd_verify_transfer(cfg, a):
    r = TR.verify(Path(a.archive), a.sha256, Path(a.extract_to), Path(a.receipt), a.sender, a.receiver, a.manifest_sha256)
    print(json.dumps({k: v for k, v in r.items() if k != "version_ids"}, indent=1))
    return 0 if not r["problems"] else 3


def cmd_status(cfg, a):
    for ex in cfg["executions"]:
        p = eval_root(cfg, ex) / "progress.json"
        print(ex["evaluation_id"], p.read_text() if p.exists() else "no progress yet")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="rcascore", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    sp = ap.add_subparsers(dest="cmd", required=True)
    for n in ("reparse-calibration", "preflight", "lock-draft", "lock-approve", "prepare-judging", "analyze", "status"):
        sp.add_parser(n)
    c = sp.add_parser("calibrate")
    c.add_argument("--overwrite-report", action="store_true")
    b = sp.add_parser("bundle"); b.add_argument("--kind", choices=["restricted", "receipts"], required=True)
    b.add_argument("--evaluation-id"); b.add_argument("--out", required=True)
    v = sp.add_parser("verify-transfer")
    for k in ("archive", "sha256", "extract-to", "receipt", "sender", "receiver"):
        v.add_argument("--" + k, required=True)
    v.add_argument("--manifest-sha256")
    j = sp.add_parser("judge")
    j.add_argument("--evaluation-id", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "verify-transfer":
        return cmd_verify_transfer(None, a)
    cfg = load_cfg(a.config)
    contract.set_parser(cfg["judge"].get("parser", "strict_v1"))
    fn = {"preflight": cmd_preflight, "reparse-calibration": cmd_reparse_calibration, "calibrate": cmd_calibrate, "lock-draft": cmd_lock_draft, "lock-approve": cmd_lock_approve,
          "prepare-judging": cmd_prepare, "bundle": cmd_bundle, "judge": cmd_judge, "analyze": cmd_analyze, "status": cmd_status}[a.cmd]
    return fn(cfg, a)


if __name__ == "__main__":
    sys.exit(main())
