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


def verify_server_record(cfg):
    """Fail-closed check that the judge endpoint is the recorded dedicated instance started with the locked parallelism."""
    rp = cfg["judge"].get("server_record")
    if not rp:
        return True, "no dedicated server record configured (server config not verified)"
    r = load_json(rp)
    pid = r["pid"]
    if not Path(f"/proc/{pid}").exists():
        return False, f"recorded judge server pid {pid} is not running"
    cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    env = dict(l.split("=", 1) for l in Path(f"/proc/{pid}/environ").read_bytes().decode(errors="replace").split("\0") if "=" in l)
    port = cfg["judge"]["base_url"].rsplit(":", 1)[-1].strip("/")
    ok = ("serve" in cmd and env.get("OLLAMA_NUM_PARALLEL") == str(cfg["judge"]["workers"]) and env.get("OLLAMA_HOST", "").endswith(":" + port)
          and env.get("CUDA_VISIBLE_DEVICES") == r["env"].get("CUDA_VISIBLE_DEVICES"))
    return ok, f"pid {pid} NUM_PARALLEL={env.get('OLLAMA_NUM_PARALLEL')} HOST={env.get('OLLAMA_HOST')} GPUS={env.get('CUDA_VISIBLE_DEVICES')} (config workers={cfg['judge']['workers']})"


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
    "parser: upstream has none (prints the reply); here the locked parser is format_tolerant_v2: exactly one candidate 'Case 1' line carrying a label 0/1/2, either as '... score N' or in the label-only form '... : N'; no salvage; multiple, out-of-range or ambiguous replies stay invalid and are preserved (the original strict_v1 calibration result is retained)",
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
    ok2, detail = verify_server_record(cfg)
    chk("judge server matches its start record and the configured workers", ok2, detail)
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


def _baseline_labels(root):
    """Labels of the sequential calibration run, re-parsed with the configured parser (read-only)."""
    import sqlite3
    db = sqlite3.connect(f"file:{root / 'journal.sqlite'}?mode=ro", uri=True)
    out = {}
    for sid, raw in db.execute("select slot_id, raw_path from slots where raw_path is not null"):
        env = json.loads((root / raw).read_bytes())
        out[sid] = contract.parse_reply((env.get("message") or {}).get("content", ""))[0]
    return out


def cmd_concurrency_run(cfg, a):
    """NON-STUDY anchors only. Runs the 150 calibration slots with N workers against a dedicated Ollama instance."""
    import sqlite3, statistics
    croot = Path(cfg["scoring_root"]) / "calibration" / VERSION
    anchors = load_json(croot / "anchors_selected.json")["anchors"]
    c2 = dict(cfg["judge"], base_url=a.base_url, workers=a.workers)
    J.check_model(c2)
    root = Path(cfg["scoring_root"]) / "concurrency" / f"w{a.workers}"
    jr = Journal(root)
    slots = CAL.build(anchors, c2, root)
    jr.load_schedule(slots)
    jr.reconcile()
    t0 = time.monotonic()
    J.run_slots(jr, c2, root / "inputs", 150, workers=a.workers, log=lambda m: None)
    wall = time.monotonic() - t0
    cols, rows = jr.export_rows()
    jr.close()
    base = _baseline_labels(croot)
    idx = {c: i for i, c in enumerate(cols)}
    import datetime as D
    t = lambda x: D.datetime.fromisoformat(x.replace("Z", "+00:00"))
    durs = sorted((t(r[idx["ended"]]) - t(r[idx["started"]])).total_seconds() for r in rows if r[idx["started"]] and r[idx["ended"]])
    same = sum(1 for r in rows if r[idx["state"]] == "completed_valid" and base.get(r[idx["slot_id"]]) == r[idx["label"]])
    labs = {}
    for r in rows:
        labs.setdefault(r[idx["opaque_id"]], {})[r[idx["call_index"]]] = r[idx["label"]] if r[idx["state"]] == "completed_valid" else None
    rep = CAL.report(anchors, labs)
    out = {"workers": a.workers, "base_url": a.base_url, "slots": len(rows), "wall_s": round(wall, 1), "throughput_calls_per_s": round(len(rows) / wall, 4),
           "states": dict(__import__("collections").Counter(r[idx["state"]] for r in rows)),
           "valid_calls": rep["calls_valid"], "aggregate_agreement": rep["aggregate_agreement"], "weak_calibration": rep["weak_calibration"],
           "per_call_label_equal_to_sequential_baseline": f"{same}/{len(rows)}",
           "slot_seconds": {"p50": round(statistics.median(durs), 2) if durs else None, "p95": round(durs[int(0.95 * (len(durs) - 1))], 2) if durs else None, "max": round(durs[-1], 2) if durs else None},
           "parser": contract.PARSER}
    write_once(root / "concurrency_report.json", json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))
    return 0


def cmd_select_concurrency(cfg, a):
    """Predeclared rule (non-study anchors only): among worker counts with 0 failed/interrupted slots, 150/150 valid calls,
    aggregate agreement at least the sequential result, and peak GPU memory <= 92% on every visible GPU, choose the highest
    throughput; a larger count must add >= 10% throughput over the best smaller passing count to be preferred."""
    base = Path(cfg["scoring_root"]) / "concurrency"
    gpu = {}
    for n in a.counts:
        f = Path(a.gpu_dir) / f"gpu_w{n}.csv"
        peak = {}
        if f.exists():
            for line in f.read_text().splitlines():
                p = [x.strip() for x in line.split(",")]
                if len(p) >= 4 and p[0].isdigit():
                    peak[p[0]] = max(peak.get(p[0], 0), int(p[2]))
        gpu[n] = peak
    rows = []
    for n in a.counts:
        rp = base / f"w{n}" / "concurrency_report.json"
        if not rp.exists():
            rows.append({"workers": n, "passed": False, "why": "no report (server failed to start or run crashed)"})
            continue
        r = load_json(rp)
        total = 97887
        why = []
        if r["states"].get("completed_valid", 0) != 150:
            why.append(f"valid calls {r['states'].get('completed_valid', 0)}/150")
        if r["aggregate_agreement"] != "30/30":
            why.append(f"aggregate agreement {r['aggregate_agreement']}")
        sel_peak = {k: v for k, v in gpu[n].items() if k in a.gpus}
        if any(v > 0.92 * total for v in sel_peak.values()):
            why.append(f"peak GPU memory {sel_peak} > 92%")
        rows.append({"workers": n, "passed": not why, "why": why, "throughput": r["throughput_calls_per_s"], "wall_s": r["wall_s"], "peak_gpu_mem_mib": sel_peak,
                     "per_call_equal_to_sequential": r["per_call_label_equal_to_sequential_baseline"], "slot_seconds": r["slot_seconds"]})
    chosen = None
    for r in sorted((x for x in rows if x["passed"]), key=lambda x: x["workers"]):
        if chosen is None or r["throughput"] >= 1.10 * chosen["throughput"]:
            chosen = r
    out = {"rule": select_rule_text(), "candidates": rows, "selected_workers": chosen["workers"] if chosen else None, "selected_throughput": chosen["throughput"] if chosen else None}
    write_once(base / "concurrency_selection.json", json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))
    return 0


def select_rule_text():
    return ("non-study anchors only; pass = 150/150 valid calls, 0 failed/interrupted, aggregate agreement 30/30, peak memory <= 92% of 97887 MiB on each used GPU; "
            "choose the highest worker count whose throughput is >= 1.10x the best smaller passing count")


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
            "concurrency": {"selection": (load_json(Path(cfg["scoring_root"]) / "concurrency" / "concurrency_selection.json") if (Path(cfg["scoring_root"]) / "concurrency" / "concurrency_selection.json").exists() else "NOT RUN"),
                            "selection_sha256": (sha256_file(Path(cfg["scoring_root"]) / "concurrency" / "concurrency_selection.json") if (Path(cfg["scoring_root"]) / "concurrency" / "concurrency_selection.json").exists() else None),
                            "judge_server_record": (load_json(cfg["judge"]["server_record"]) if cfg["judge"].get("server_record") and Path(cfg["judge"]["server_record"]).exists() else None),
                            "workers_locked": cfg["judge"].get("workers")},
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
    ok2, detail = verify_server_record(cfg)
    if not ok2:
        raise SystemExit("judge server does not match its record: " + detail)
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


def cmd_review_materials(cfg, a):
    """After the approved lock and extraction: blinded nonclinical review files + private key (restricted)."""
    refs = load_references(cfg)
    rows_by, roots = {}, {}
    for ex in cfg["executions"]:
        require_lock(cfg, ex)
        roots[ex["evaluation_id"]] = eval_root(cfg, ex)
        rows_by[ex["evaluation_id"]] = [json.loads(l) for l in open(roots[ex["evaluation_id"]] / "prediction_extraction.jsonl", encoding="utf-8")]
    any_rows = next(iter(rows_by.values()))
    unseen = {r["case_id"] for r in any_rows if r["stratum"] == "unseen"}
    expo = {r["case_id"] for r in any_rows if r["stratum"] == "exposed"}
    sample = RP.review_sample(unseen, expo)
    ids = {r["case_id"] for r in sample}
    out = Path(cfg["scoring_root"]) / "review"
    for ev, (items, key) in RP.review_items(rows_by, refs, ids).items():
        import io
        b = io.StringIO()
        w = csv.DictWriter(b, fieldnames=list(items[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(items)
        write_once(out / ev / "review_items_BLINDED.csv", b.getvalue())
        write_once(out / ev / "review_key_PRIVATE.json", json.dumps(key, indent=1, sort_keys=True))
        print(ev, "review items:", len(items), "(counts only)")
    write_once(out / "review_sample_case_ids.json", json.dumps(sample, indent=1))
    return 0


def cmd_review_agreement(cfg, a):
    """Judge vs nonclinical reviewer. Reads the completed reviewer CSV; never replaces official judge grades."""
    ex = next(e for e in cfg["executions"] if e["evaluation_id"] == a.evaluation_id)
    root = eval_root(cfg, ex)
    key = load_json(Path(cfg["scoring_root"]) / "review" / ex["evaluation_id"] / "review_key_PRIVATE.json")
    epr = {r["run_id"]: r for r in csv.DictReader(open(root / "analysis_outputs" / "endpoint_status.csv", encoding="utf-8"))}
    rev = {r["item_id"]: r for r in csv.DictReader(open(a.reviewer_csv, encoding="utf-8"))}
    pairs, rows, missing = [], [], 0
    for iid, k in sorted(key.items()):
        lab = (rev.get(iid, {}).get("reviewer_label_0_1_2") or "").strip()
        j = epr[k["run_id"]]["ordinal"]
        if lab not in ("0", "1", "2") or j in ("", None):
            missing += 1
            continue
        pairs.append((int(float(j)), int(lab)))
        rows.append({"item_id": iid, "case_id": k["case_id"], "judge": int(float(j)), "reviewer": int(lab), "ambiguous": rev[iid].get("ambiguous_Y_N", "")})
    cross = {f"judge{a_}_rev{b}": sum(1 for x, y in pairs if x == a_ and y == b) for a_ in range(3) for b in range(3)}
    res = {"evaluation_id": ex["evaluation_id"], "items_in_sample": len(key), "compared": len(pairs), "not_compared": missing,
           "raw_agreement": (sum(x == y for x, y in pairs) / len(pairs)) if pairs else None, "linear_weighted_kappa": RP.weighted_kappa(pairs),
           "cross_tab": cross, "note": "nonclinical reviewer; judge grades are not replaced; repeated source IDs are not independent subjects"}
    write_once(Path(cfg["scoring_root"]) / "review" / ex["evaluation_id"] / "review_agreement.json", json.dumps({**res, "rows": rows}, indent=1))
    print(json.dumps(res, indent=1))
    return 0


def cmd_status(cfg, a):
    for ex in cfg["executions"]:
        p = eval_root(cfg, ex) / "progress.json"
        print(ex["evaluation_id"], p.read_text() if p.exists() else "no progress yet")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="rcascore", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config")
    sp = ap.add_subparsers(dest="cmd", required=True)
    for n in ("review-materials", "reparse-calibration", "preflight", "lock-draft", "lock-approve", "prepare-judging", "analyze", "status"):
        sp.add_parser(n)
    c = sp.add_parser("calibrate")
    c.add_argument("--overwrite-report", action="store_true")
    b = sp.add_parser("bundle"); b.add_argument("--kind", choices=["restricted", "receipts"], required=True)
    b.add_argument("--evaluation-id"); b.add_argument("--out", required=True)
    v = sp.add_parser("verify-transfer")
    for k in ("archive", "sha256", "extract-to", "receipt", "sender", "receiver"):
        v.add_argument("--" + k, required=True)
    v.add_argument("--manifest-sha256")
    cr = sp.add_parser("concurrency-run"); cr.add_argument("--workers", type=int, required=True); cr.add_argument("--base-url", required=True)
    sc = sp.add_parser("select-concurrency"); sc.add_argument("--counts", type=int, nargs="+", required=True); sc.add_argument("--gpu-dir", required=True)
    sc.add_argument("--gpus", nargs="+", default=["2", "3"])
    ra = sp.add_parser("review-agreement"); ra.add_argument("--evaluation-id", required=True); ra.add_argument("--reviewer-csv", required=True)
    j = sp.add_parser("judge")
    j.add_argument("--evaluation-id", required=True)
    a = ap.parse_args(argv)
    if a.cmd == "verify-transfer":
        return cmd_verify_transfer(None, a)
    cfg = load_cfg(a.config)
    contract.set_parser(cfg["judge"].get("parser", "strict_v1"))
    fn = {"preflight": cmd_preflight, "review-materials": cmd_review_materials, "review-agreement": cmd_review_agreement, "concurrency-run": cmd_concurrency_run, "select-concurrency": cmd_select_concurrency, "reparse-calibration": cmd_reparse_calibration, "calibrate": cmd_calibrate, "lock-draft": cmd_lock_draft, "lock-approve": cmd_lock_approve,
          "prepare-judging": cmd_prepare, "bundle": cmd_bundle, "judge": cmd_judge, "analyze": cmd_analyze, "status": cmd_status}[a.cmd]
    return fn(cfg, a)


if __name__ == "__main__":
    sys.exit(main())
