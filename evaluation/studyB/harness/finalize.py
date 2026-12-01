"""Mechanical validation and hand-over files for a finished study (protocol §8, §8.2, §9).
Factual counts only: no scores, no relevance or correctness judgments."""
from __future__ import annotations

import collections
import csv
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402

REQUIRED = ["run_manifest.json", "command.txt", "events.jsonl", "model_calls.jsonl", "requests.jsonl",
            "deliveries.jsonl", "snapshots.jsonl", "claims.jsonl", "links.jsonl", "final_response.json",
            "errors.jsonl", "resources.json", "stdout.log", "stderr.log"]


def jl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def main(study: Path) -> None:
    plan = list(csv.DictReader((study / "run_plan.csv").open()))
    attempts = list(csv.DictReader((study / "attempts.csv").open()))
    checks, inventory = [], []
    for row in plan:
        rd = study / "runs" / row["run_id"]
        missing = [f for f in REQUIRED if not (rd / f).exists()]
        native = [f for f in (rd / "native").rglob("*") if f.is_file()] if (rd / "native").exists() else []
        issues = []
        if missing:
            issues.append(f"missing files: {missing}")
        if not native:
            issues.append("no native output")
        for name in ("events", "requests", "deliveries", "snapshots", "model_calls"):
            p = rd / f"{name}.jsonl"
            if p.exists():
                rows = jl(p)
                idx = [r.get("event_index") for r in rows]
                if idx != list(range(len(rows))):
                    issues.append(f"{name}: event_index not 0..n-1")
                if any(r.get("run_id") != row["run_id"] or r.get("case_id") != row["case_id"] for r in rows):
                    issues.append(f"{name}: run/case id mismatch")
        req_ids = [r["request_id"] for r in jl(rd / "requests.jsonl") if "request_id" in r] \
            if (rd / "requests.jsonl").exists() else []
        if len(req_ids) != len(set(req_ids)):
            issues.append("duplicate request ids")
        dels = jl(rd / "deliveries.jsonl") if (rd / "deliveries.jsonl").exists() else []
        bad_ref = [d["request_id"] for d in dels if d.get("request_id") and d["request_id"] not in req_ids]
        if bad_ref:
            issues.append(f"deliveries reference unknown requests: {bad_ref[:3]}")
        case = C.load_case(Path(json.load(open(rd / "run_manifest.json"))["case"]))
        known = set(C.held_items(case)) | {i["item_id"] for i in case.get("initial_items", [])}
        unknown = sorted({d["original_item_id"] for d in dels if d.get("original_item_id")} - known)
        if unknown:
            issues.append(f"deliveries of items not in the case: {unknown}")
        att = [a for a in attempts if a["run_id"] == row["run_id"]]
        if len(att) != 1:
            issues.append(f"{len(att)} attempts in ledger")
        res = json.load(open(rd / "resources.json")) if (rd / "resources.json").exists() else {}
        fin = json.load(open(rd / "final_response.json")) if (rd / "final_response.json").exists() else {}
        by_type = collections.Counter(d.get("arrival_type") for d in dels)
        checks.append({"run_id": row["run_id"], "ok": not issues, "issues": issues})
        inventory.append({"run_id": row["run_id"], "case_id": row["case_id"], "arm": row["arm"],
                          "status": att[0]["status"] if att else "not_attempted",
                          "operational_stop": fin.get("operational_stop_category"),
                          "answer_emitted": bool(fin.get("answer")), "elapsed_s": att[0]["elapsed_s"] if att else "",
                          "model_calls": res.get("model_calls"), "role_jobs": res.get("completed_role_jobs", "not_applicable"),
                          "job_failures": res.get("job_failures", "not_applicable"),
                          "requests_dispatched": res.get("external_requests_dispatched"),
                          "requests_denied_by_cap": res.get("external_requests_denied", "not_applicable"),
                          "records_requested": by_type.get("requested", 0), "records_unsolicited": by_type.get("unsolicited", 0),
                          "records_off_topic": by_type.get("off_topic", 0), "no_match_replies": by_type.get("unavailable_no_match", 0),
                          "records_all_upfront": by_type.get("all_upfront", 0),
                          "prompt_tokens": res.get("prompt_tokens"), "output_tokens": res.get("output_tokens")})
    C.write_json(study / "mechanical_validation.json", {"written": C.utc_now(), "planned": len(plan),
                                                         "attempted": len(attempts), "checks": checks,
                                                         "all_ok": all(c["ok"] for c in checks)})
    with (study / "execution_inventory.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(inventory[0]))
        w.writeheader()
        w.writerows(inventory)
    tl = study / "case_timelines"
    tl.mkdir(exist_ok=True)
    for cid in sorted({r["case_id"] for r in plan}):
        lines = [f"# {cid}: factual timeline per arm (no scores)", ""]
        for row in [r for r in plan if r["case_id"] == cid]:
            rd = study / "runs" / row["run_id"]
            fin = json.load(open(rd / "final_response.json"))
            lines += [f"## {row['arm']} ({row['run_id']})", "",
                      "Initial: " + ", ".join(d["original_item_id"] for d in jl(rd / "deliveries.jsonl")
                                              if d.get("arrival_type") == "initial")]
            for s in jl(rd / "snapshots.jsonl"):
                if row["arm"] == "B3" and s.get("confidences") is not None:
                    lines.append(f"- belief {s['checkpoint_reason']} (round {s.get('belief_round')}, level {s.get('level')}): "
                                 + json.dumps(s["confidences"], ensure_ascii=False))
                elif row["arm"] == "B2":
                    lines.append(f"- turn {s.get('turn')} clock {s.get('simulated_clock')}: action {s.get('action')}; "
                                 f"differential: " + "; ".join(c["explanation"] for c in s.get("differential", [])))
            for r in [x for x in jl(rd / "requests.jsonl") if "request_id" in x]:
                lines.append(f"- request {r['request_id']}: \"{(r.get('raw_wording') or '')[:120]}\" -> "
                             + json.dumps(r.get("reply") if "reply" in r else
                                          [e.get("source_item_ids") or e.get("event") for e in r.get("replies", [])]
                                          if r.get("dispatched") else r.get("final_state") or r.get("status"), ensure_ascii=False))
            for d in jl(rd / "deliveries.jsonl"):
                if d.get("arrival_type") == "unsolicited":
                    lines.append(f"- unsolicited arrival {d['original_item_id']} at clock {d.get('simulated_clock')}")
            lines += [f"- final ({fin.get('operational_stop_category')}): {fin.get('answer')!r}", ""]
        (tl / f"{cid}.md").write_text("\n".join(lines), encoding="utf-8")
    sums = []
    for f in sorted(p for p in study.rglob("*") if p.is_file() and p.name != "artifact_checksums.sha256"
                    and "experiment_harness/__pycache__" not in str(p)):
        sums.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(study)}")
    (study / "artifact_checksums.sha256").write_text("\n".join(sums) + "\n", encoding="utf-8")
    print(json.dumps({"all_ok": all(c["ok"] for c in checks),
                      "issues": [c for c in checks if not c["ok"]], "files_checksummed": len(sums)}, indent=1))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
