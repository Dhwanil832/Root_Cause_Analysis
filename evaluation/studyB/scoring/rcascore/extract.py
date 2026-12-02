"""Prediction extraction, endpoint classification and the deterministic judge schedule (EVAL v2.1 A4, A5, A9).

Extraction reads ONLY runs/<run_id>/final_response.json (the harness-normalized final answer) plus ledger rows.
It never selects among candidates, never rewrites text, never substitutes a report for a missing answer.
"""
from __future__ import annotations

import csv
import json
import random
from pathlib import Path

from . import contract, judge
from .util import atomic_write, canon, sha256_bytes, sha256_file

SEED = 20261128
SLOTS_PER_PREDICTION = 5


def read_ledger(study: Path):
    with open(study / "run_plan.csv", encoding="utf-8") as fh:
        plan = list(csv.DictReader(fh))
    att = {}
    with open(study / "attempts.csv", encoding="utf-8") as fh:
        for a in csv.DictReader(fh):
            att.setdefault(a["run_id"], []).append(a)
    return plan, att


def extract_one(study: Path, plan_row: dict, attempts: list, exposed_ids: set):
    rid, cid = plan_row["run_id"], plan_row["case_id"]
    primary = sorted(attempts, key=lambda a: int(a["attempt"]))[0] if attempts else None
    row = {"run_id": rid, "case_id": cid, "arm": plan_row["arm"], "stratum": "exposed" if cid in exposed_ids else "unseen",
           "native_status": primary["status"] if primary else "not_attempted",
           "operational_stop": primary["operational_stop"] if primary else "", "answer": None, "report": None,
           "answer_report_source": None, "final_response_sha256": None, "abstention_flag": False,
           "exit_code": primary["exit_code"] if primary else "", "runtime_failure_flag": False, "errors_jsonl_bytes": None,
           "ambiguity": None, "endpoint_class": None}
    if primary is not None:
        ej = study / "runs" / rid / "errors.jsonl"
        row["errors_jsonl_bytes"] = ej.stat().st_size if ej.exists() else None
        row["runtime_failure_flag"] = primary["exit_code"] not in ("0", "") or bool(row["errors_jsonl_bytes"])
    if primary is None:
        row["endpoint_class"] = "not_attempted"  # unresolved: never a known failure
        return row
    fp = study / "runs" / rid / "final_response.json"
    if not fp.exists():
        row["endpoint_class"] = "no_assessable_prediction"  # valid attempt, no final output
        row["ambiguity"] = "no_final_response_file"
        return row
    row["final_response_sha256"] = sha256_file(fp)
    row["answer_report_source"] = f"runs/{rid}/final_response.json"
    try:
        fin = json.loads(fp.read_bytes())
    except Exception:
        row["endpoint_class"] = "ambiguous_review_required"
        row["ambiguity"] = "final_response_unparseable"
        return row
    ans, rep = fin.get("answer"), fin.get("report")
    if (ans is not None and not isinstance(ans, str)) or (rep is not None and not isinstance(rep, str)):
        row["endpoint_class"] = "ambiguous_review_required"
        row["ambiguity"] = "answer_or_report_not_a_string"
        return row
    row["answer"], row["report"] = ans, rep
    row["abstention_flag"] = fin.get("status") == "insufficient" or fin.get("operational_stop_category") == "explicit_unresolved_or_abstention"
    row["endpoint_class"] = "assessable" if (ans or "").strip() else "no_assessable_prediction"
    return row


def run_extraction(study: Path, exposed_ids: set, out_jsonl: Path):
    plan, att = read_ledger(study)
    rows = [extract_one(study, p, att.get(p["run_id"], []), exposed_ids) for p in sorted(plan, key=lambda r: r["run_id"])]
    atomic_write(out_jsonl, "".join(canon(r) + "\n" for r in rows))
    return rows


def load_overrides(path):
    """Owner/audit-supplied quarantine or block decisions: run_id,status,reason. Statuses: quarantine|blocked."""
    if not path or not Path(path).exists():
        return {}
    return {r["run_id"]: r for r in csv.DictReader(open(path, encoding="utf-8"))}


def build_schedule(rows, references: dict, cfg: dict, evaluation_id: str, seed=SEED):
    """Deterministic. Opaque ID = sha256(seed:evaluation_id:run_id)[:16]. Slot order = Random(seed).shuffle over
    sorted (run_id, call_index). Seeds 0-4 per call index. Returns (schedule_rows, inputs dict opaque->{system,user})."""
    elig = sorted((r for r in rows if r["endpoint_class"] == "assessable" and not r.get("override")), key=lambda r: r["run_id"])
    slots, inputs = [], {}
    for r in elig:
        oid = sha256_bytes(f"{seed}:{evaluation_id}:{r['run_id']}".encode())[:16]
        sysm, user = contract.message_texts(r["answer"], r["report"], references[r["case_id"]], cfg.get("input_policy", "prediction_plus_report"))
        inputs[oid] = {"system": sysm, "user": user}
        for k in range(1, SLOTS_PER_PREDICTION + 1):
            body = judge.build_body(cfg, sysm, user, k - 1)
            slots.append({"slot_id": f"{oid}-{k}", "opaque_id": oid, "call_index": k, "seed": k - 1, "request_hash": judge.request_hash(body), "run_id": r["run_id"]})
    random.Random(seed).shuffle(slots)
    for i, s in enumerate(slots):
        s["ord"] = i
    return slots, inputs


def endpoint_rows(rows, aggregates: dict, overrides: dict, oid_of: dict):
    """Mutually exclusive endpoint status per planned cell + binary endpoints (1/0/None).
    ordinal None => NA. known failure => exact=relevant=0. unresolved => None."""
    out = []
    for r in rows:
        ov = overrides.get(r["run_id"])
        ec, ordinal, status = r["endpoint_class"], None, None
        exact = rel = None
        if ov:
            status = "quarantined" if ov["status"] == "quarantine" else "blocked"
        elif ec == "no_assessable_prediction":
            status, exact, rel = "no_assessable_prediction_known_failure", 0, 0
        elif ec == "assessable":
            ag = aggregates.get(oid_of.get(r["run_id"]))
            if ag is None:
                status = "judge_unscheduled_or_missing"
            elif not ag["scorable"]:
                status = "judge_unscorable"
            else:
                status, ordinal = "judged", ag["median"]
                exact, rel = int(ordinal == 2), int(ordinal >= 1)
        elif ec == "ambiguous_review_required":
            status = "unresolved_extraction"
        else:
            status = "not_attempted_unresolved"
        out.append({"run_id": r["run_id"], "case_id": r["case_id"], "arm": r["arm"], "stratum": r["stratum"],
                    "native_status": r["native_status"], "abstention_flag": r["abstention_flag"],
                    "exit_code": r.get("exit_code", ""), "runtime_failure_flag": r.get("runtime_failure_flag", False),
                    "endpoint_status": status, "ordinal": ordinal, "exact": exact, "relevant": rel,
                    "override_reason": ov["reason"] if ov else ""})
    return out
