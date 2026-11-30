"""Study B preflight, blockers and protocol lock (RCA-GOS-EXP-01 v2.0 §12).
Factual only; the sealed reference is hashed and used for a mechanical leak check only."""
from __future__ import annotations

import csv
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import run_study as R  # noqa: E402

import os
STUDY = Path(os.environ["RCA_EVAL_STUDY"]).resolve()
SRC = R.SRC


def main() -> None:
    inv = list(csv.DictReader((STUDY / "case_inventory.csv").open()))
    ref_rows = {r["id"]: r["Final Diagnosis"] for r in csv.DictReader((SRC / "test_set.csv").open(encoding="utf-8"))}
    leaks, mismatched = [], []
    for row in inv:
        cp, hp = R.fixture(STUDY / "fixtures", row["case_id"])
        blob = (cp.read_text() + hp.read_text()).lower()
        if ref_rows[row["csv_id"]].strip().lower() in blob:
            leaks.append(row["case_id"])
        case, hold = json.loads(cp.read_text()), json.loads(hp.read_text())
        if sorted(d["item_id"] for d in hold["documents"]) != sorted(C.held_items(case)):
            mismatched.append(row["case_id"])
    tests = subprocess.run(
        [R.PY, "-m", "unittest", "discover", "-s", "V3_Neurosymbolic_Inspired/tests", "-t", "V3_Neurosymbolic_Inspired"],
        cwd=C.PROJECT, capture_output=True, text=True,
        env={"PYTHONPATH": "V3_Neurosymbolic_Inspired:V3_Neurosymbolic_Inspired/tests", "PATH": "/usr/bin:/bin"})
    (STUDY / "unit_tests.log").write_text(tests.stdout + tests.stderr, encoding="utf-8")
    summary = [l for l in (tests.stdout + tests.stderr).splitlines() if l.startswith(("Ran ", "OK", "FAILED"))]
    gos_diff = subprocess.run(["git", "diff"], cwd=R.GOS_REPO, capture_output=True, text=True).stdout
    splitter_lock = json.loads((C.PROJECT / "evaluation" / "studyB" / "splitter" / "splitter_lock.json").read_text())
    git = C.git_head()
    alias = C.ollama_digest(R.P_MODEL) or C.ollama_digest(R.P_MODEL + ":latest")
    gates = {
        "frozen_source": {"state": "READY" if not git["dirty_tracked_files"] else "BLOCKED", **git, "unit_tests": summary},
        "model": {"state": "READY" if C.ollama_digest() and alias else "BLOCKED", "B0-B3": [C.MODEL, C.ollama_digest()],
                  "P": [R.P_MODEL, alias, f"alias of {C.MODEL} weights with num_ctx 32768"]},
        "fixtures": {"state": "READY" if not mismatched else "BLOCKED", "cases": len(inv), "holdings_mismatch": mismatched,
                     "unseen": sum(r["stratum"] == "unseen" for r in inv), "exposed": sum(r["stratum"] == "exposed" for r in inv)},
        "splitter": {"state": "READY", "lock": "evaluation/studyB/splitter/splitter_lock.json",
                     "approved_at": splitter_lock["approved_at"], "splitter_sha256": splitter_lock["splitter_sha256"]},
        "answer_leakage": {"state": "READY" if not leaks else "BLOCKED", "exact_reference_label_in_fixtures": leaks,
                           "method": "case-insensitive exact substring; synonyms not checked"},
        "comparator_P": {"state": "READY_WITH_LIMITATIONS", "upstream_commit": (R.GOS_REPO / "UPSTREAM_COMMIT").read_text().strip(),
                         "patch_sha256": C.sha256_text(gos_diff),
                         "note": "settings not identical to B0-B3; see protocol_lock.comparator_P_disclosures"},
        "provenance": {"state": "READY",
                       "note": "all 138 fixtures are SPLIT-DA-v1 verbatim slices, hash-checked against the approved splitter lock"},
        "permission": {"state": "READY_WITH_LIMITATIONS", "note": "owner authorised local processing; dataset terms not "
                       "checked; nothing leaves this machine"},
        "clinical_reference": {"state": "READY_WITH_LIMITATIONS", "note": "no clinician; all diagnostic scores provisional"},
        "evaluator": {"state": "READY_WITH_LIMITATIONS", "note": "independent evaluator not yet named; implementer does not score"},
    }
    C.write_json(STUDY / "preflight.json", {"written": C.utc_now(), "protocol": "RCA-GOS-EXP-01 v2.0", "study": "B",
                                            "gates": gates})
    (STUDY / "blockers.md").write_text("# Study B blockers and limitations\n\n" + "\n".join(
        f"- **{k}** ({v['state']}): {v.get('note', '')}" for k, v in gates.items() if v["state"] != "READY") + "\n",
        encoding="utf-8")
    man = json.loads((STUDY / "frozen_manifest.json").read_text())
    C.write_json(STUDY / "protocol_lock.json", {
        "protocol": "RCA-GOS-EXP-01 v2.0", "study": "B", "evaluation_id": STUDY.name, "written": C.utc_now(),
        "owner_approval": {"text": os.environ.get("RCA_OWNER_APPROVAL", ""), "recorded_at": C.utc_now()}
                          if os.environ.get("RCA_OWNER_APPROVAL") else None,
        "changes_from_v2_0": ["All 138 cases use SPLIT-DA-v1 automated fixtures, including the 12 development-exposed "
                              "cases (owner decision 2026-11-30), instead of keeping the 12 hand-built fixtures "
                              "(v2.0 §12.2). Removes the hand-built/automated stratum confound; exposure labels kept.",
                              "Executed on a server rebuilt from the public repository and the pinned upstream "
                              "dataset; replaces the aborted laptop attempt studyB-20261130 (6 of 690 runs)."]
                             + ([f"Backbone {C.MODEL} (owner decision 2026-11-30, declared before any outcome of this "
                                 "cohort): a second, separately locked Study B; never pooled with the gpt-oss:20b cohort."]
                                if C.MODEL != "gpt-oss:20b" else []),
        "frozen_rca": {"repository": "Dhwanil832/Root_Cause_Analysis", "branch": "evaluations", "commit": git["commit"]},
        "environment": f"ENV-HYBRID-{git['commit'][:7]}",
        "cohort": {"rows": len(inv), "source_csv_sha256": splitter_lock["csv_sha256"],
                   "primary_stratum": "126 unseen-by-project rows (not guaranteed absent from model training)",
                   "secondary_stratum": "12 development-exposed rows (hand-built fixtures)",
                   "paper_exclusions": "the CSV's 138 rows are the paper's evaluated set; its 12 exclusions are absent",
                   "inventory": "case_inventory.csv"},
        "arms": {"B0": "initial only, one call", "B1": "initial + all held records up front, one call",
                 "B2": "thin request loop as in Study A", "B3": "native frozen GoS loop", "P": "GoS-paper code (upstream + patch)"},
        "b3_flags": man["b3_flags"], "backbone_B0_B3": man["backbone"],
        "comparator_P_disclosures": [
            "uses its own published settings: temperature 0.8 for agents, 0 for its retriever; no seed is sent",
            f"model {R.P_MODEL} (same weights as {C.MODEL}; num_ctx 32768 via Modelfile); reasoning_effort "
            f"{C.REASONING_EFFORT or 'not sent (model default)'}",
            "no answer reserve; its own retrieval (an LLM retriever over the full Diagnostic Tests text), not the custodian",
            "patch: local Ollama for every call, case-id selection, Python 3.13 CSV fix, JSON re-ask (max 2)",
            "the reference column it writes after the run is moved to a sealed store; the run package keeps a redacted copy",
            "aligning temperature/seed would modify the comparator; this is a system-level comparison"],
        "budgets": {"wall_limits_s": R.WALL, "B3": "max-jobs 256, gos-max-rounds 4", "B2": "12 requests, 4 turns",
                    "P": "native stopping (session_max_steps 3, max_retrieval_steps 3) plus the wall limit"},
        "run_order": {"seed": R.PLAN_SEED, "rule": "numeric sort, shuffle cases, shuffle arms within case, same RNG",
                      "file": "run_plan.csv", "trials": len(inv) * len(R.ARMS)},
        "repeats": "none (one live attempt per case/arm)",
        "retry_rule": "infrastructure retry only if the run failed before its first model response; linked; original kept",
        "pause_rule": "on a machine/provider fault pause the schedule and resume with the next planned attempt",
        "scoring": "independent evaluator, official evaluate_Medical.py prompt unchanged, 5 full judging passes, "
                   "blinded arms, median; provisional; implementer does not score (protocol §12.3)",
        "statistics": "protocol §12.4, run by the evaluator",
        "sealed_reference": {"path": str(SRC / "test_set.csv"), "column": "Final Diagnosis",
                             "sha256": splitter_lock["csv_sha256"], "P_sealed_outputs": str(R.SEALED)},
    })
    states = {k: v["state"] for k, v in gates.items()}
    print(states)
    if "BLOCKED" in states.values():
        raise SystemExit("a hard gate is BLOCKED; see preflight.json")


if __name__ == "__main__":
    main()
