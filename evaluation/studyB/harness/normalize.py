"""Read-only normalisation of native/baseline raw output into the protocol §8.1 files.

Nothing here judges meaning. Fields the runtime does not expose are null with a reason;
nothing is invented. The raw output stays in native/ untouched.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import common as C

NOT_OBS = "not_observed: the runtime does not expose this field"


def _tokens(calls: list[dict[str, Any]]) -> dict[str, Any]:
    known = [c for c in calls if isinstance(c.get("tokens"), dict) and "prompt_eval_count" in c["tokens"]]
    return {"calls_with_token_counts": len(known), "calls_without": len(calls) - len(known),
            "prompt_tokens": sum(c["tokens"].get("prompt_eval_count", 0) for c in known),
            "output_tokens": sum(c["tokens"].get("eval_count", 0) for c in known)}


def _model_calls(raw: dict[str, Any]) -> list[dict[str, Any]]:
    calls = list(raw.get("model_calls") or [])
    rows = []
    for i, ex in enumerate(raw.get("model_exchanges") or []):
        call = calls[i] if i < len(calls) and calls[i].get("task") == ex.get("task") else {}
        rows.append({"call_id": f"call-{ex.get('index', i)}", "role_task": ex.get("task"),
                     "provider": "ollama_native", "model": C.MODEL, "prompt_sha256": ex.get("prompt_sha256"),
                     "source": ex.get("source"), "output": ex.get("output"), "failure": ex.get("failure"),
                     "tokens": call.get("tokens"), "latency_seconds": call.get("latency_seconds"),
                     "prompt_text": "not_stored: only the prompt hash is recorded natively"})
    return rows


def normalize_b3(raw: dict[str, Any], initial: list[dict[str, str]]) -> dict[str, list | dict]:
    trace = raw.get("closed_loop_simulation", {}).get("outward_trace", [])
    meta = raw.get("run_metadata", {})
    belief = meta.get("belief") or {}
    board = raw.get("board", {})
    reqs = {r["request_id"]: r for r in board.get("requests", [])}
    events = [{"event_type": "initial_material", "source_item_ids": [i["item_id"] for i in initial],
               "simulated_clock": 0, "actor": "intake"}]
    for e in trace:
        events.append({"event_type": e.get("event"), "simulated_clock": e.get("clock"), "actor": "custodian/driver",
                       "request_id": e.get("request_id"), "source_item_ids": e.get("source_item_ids") or e.get("item_ids"),
                       "payload": e})
    for h in belief.get("history", []):
        events.append({"event_type": f"belief:{h.get('event')}", "simulated_clock": None, "actor": "lead_gos_loop",
                       "payload": h, "note": "belief history has no native clock; ordered by belief round"})
    for le in raw.get("lead_events", []):
        events.append({"event_type": f"lead:{le.get('kind')}", "simulated_clock": None, "actor": "lead",
                       "payload_ref": le.get("event_id")})
    dispatched = {e["request_id"]: e for e in trace if e.get("event") == "outward_request_dispatched"}
    replies: dict[str, list] = {}
    deliveries = [{"delivery_id": f"init:{i['item_id']}", "request_id": None, "arrival_type": "initial",
                   "original_item_id": i["item_id"], "simulated_clock": 0} for i in initial]
    for e in trace:
        kind = e.get("event")
        if kind == "synthetic_custodian_replied":
            for sid in e.get("source_item_ids", []):
                deliveries.append({"delivery_id": f"{sid}__reply__{e['request_id']}", "request_id": e["request_id"],
                                   "arrival_type": "off_topic" if e.get("stance") == "off_topic" else "requested",
                                   "original_item_id": sid, "stance": e.get("stance"), "simulated_clock": e.get("clock")})
            replies.setdefault(e["request_id"], []).append(e)
        elif kind == "synthetic_custodian_no_match":
            deliveries.append({"delivery_id": f"no-record-{e['request_id']}", "request_id": e["request_id"],
                               "arrival_type": "unavailable_no_match", "original_item_id": None,
                               "simulated_clock": e.get("clock")})
            replies.setdefault(e["request_id"], []).append(e)
        elif kind == "fixture_material_arrival":
            for sid in e.get("item_ids", []):
                deliveries.append({"delivery_id": f"{e['submission_id']}:{sid}", "request_id": None,
                                   "arrival_type": "unsolicited", "original_item_id": sid,
                                   "simulated_clock": e.get("clock")})
    seen, requests = set(), []
    for rid, r in reqs.items():
        requests.append({"request_id": rid, "slot_ids": r.get("slot_ids"), "origin_ids": r.get("origin_ids"),
                         "raw_wording": r.get("wording"), "final_state": r.get("state"),
                         "dispatched": rid in dispatched, "replies": replies.get(rid, []),
                         "is_revision_of": rid[:-3] if rid.endswith(":v2") else None})
    for d in deliveries:
        oid = d.get("original_item_id")
        d["new_to_investigator"] = bool(oid) and oid not in seen
        if oid:
            seen.add(oid)
    snapshots = [{"snapshot_id": f"belief-{i}", "checkpoint_reason": h.get("event"), "belief_round": h.get("round"),
                  "level": h.get("level"), "confidences": h.get("confidences"),
                  "board_version": None, "board_snapshot": NOT_OBS + " (only the final board is saved)"}
                 for i, h in enumerate(belief.get("history", []))]
    snapshots.append({"snapshot_id": "final", "checkpoint_reason": "termination",
                      "board_version": raw.get("board_version"), "hypotheses": belief.get("hypotheses")})
    claims = [{"claim_id": c.get("claim_id"), "text": c.get("text"), "native": c,
               "standing": board.get("claim_standing", {}).get(c.get("claim_id"))} for c in board.get("claims", [])]
    claims += [{"assessment_id": a.get("assessment_id"), "claim_id": a.get("claim_id"), "material_id": a.get("material_id"),
                "material_version": a.get("material_version"), "passage_id": a.get("passage_id"),
                "exact_text": a.get("exact_text"), "effect": a.get("effect"), "status": a.get("status"),
                "record_type": "assessment"} for a in board.get("assessments", [])]
    links = [{"link_id": l.get("link_id"), "native": l} for l in board.get("causal_links", [])]
    pred = belief.get("prediction")
    if pred is None:
        stop = "no_answer: " + (meta.get("failure") or {}).get("type", "quiescent_or_budget")
    elif pred.get("by") == "fallback":
        stop = "fallback_answer"
    else:
        stop = "round_cap_forced_answer" if pred.get("forced") else "explicit_final_answer"
    final = {"answer": (pred or {}).get("answer"), "report": (pred or {}).get("report"), "prediction": pred,
             "alternatives_at_end": belief.get("hypotheses"), "native_status": meta.get("run_status"),
             "operational_stop_category": stop, "belief_phase": belief.get("phase"),
             "pending_requests": [r["request_id"] for r in requests if r["final_state"] in
                                  {"assessor_review", "approved", "sent", "waiting_response", "revision"}],
             "failure": meta.get("failure")}
    calls = _model_calls(raw)
    resources = {"completed_role_jobs": len(meta.get("completed_role_jobs", [])),
                 "role_job_budget": meta.get("role_job_budget"), "job_failures": len(meta.get("job_failures") or []),
                 "model_calls": len(calls), "external_requests_dispatched": len(dispatched),
                 "unique_source_records_received": len({d["original_item_id"] for d in deliveries
                                                        if d.get("original_item_id") and d["arrival_type"] != "initial"}),
                 **_tokens(list(raw.get("model_calls") or []))}
    errors = [{"error": f} for f in (meta.get("job_failures") or [])] + ([{"error": meta["failure"]}] if meta.get("failure") else [])
    return {"events": events, "requests": requests, "deliveries": deliveries, "snapshots": snapshots,
            "claims": claims, "links": links, "model_calls": calls, "final": final, "resources": resources,
            "errors": errors}


def normalize_baseline(raw: dict[str, Any], initial: list[dict[str, str]]) -> dict[str, list | dict]:
    out = raw.get("output") or {}
    deliveries = [{"delivery_id": f"init:{i['item_id']}", "request_id": None, "arrival_type": "initial",
                   "original_item_id": i["item_id"], "simulated_clock": 0} for i in initial]
    if raw["arm"] == "B1":
        deliveries += [{"delivery_id": f"upfront:{d}", "request_id": None, "arrival_type": "all_upfront",
                        "original_item_id": d, "simulated_clock": 0} for d in raw.get("upfront_item_ids", [])]
    seen = {i["item_id"] for i in initial}
    for r in raw.get("received", []):
        oid = r["item_id"] if r["delivery"] in {"requested", "off_topic", "unsolicited"} else None
        deliveries.append({"delivery_id": f"{r['item_id']}@{r.get('in_reply_to')}", "request_id": r.get("in_reply_to"),
                           "arrival_type": {"no_record": "unavailable_no_match"}.get(r["delivery"], r["delivery"]),
                           "original_item_id": oid, "new_to_investigator": bool(oid) and oid not in seen})
        if oid:
            seen.add(oid)
    requests = [{"request_id": r["request_id"], "slot_ids": None, "raw_wording": r["request"], "why": r["why"],
                 "turn": r["turn"], "dispatched": True, "reply": r["reply"],
                 "mapped_arguments": {"RequestView.text": r["request"], "slots": []}}
                for r in raw.get("requests", [])]
    denied = [e for e in raw.get("events", []) if e["event_type"] == "request_denied_cap"]
    requests += [{"request_id": e["request_id"], "raw_wording": e["raw_wording"], "dispatched": False,
                  "status": "denied_by_cap"} for e in denied]
    snapshots = [{"snapshot_id": f"turn-{c['turn']}", "checkpoint_reason": "b2_decision", **c}
                 for c in raw.get("checkpoints", [])]
    final_obj = out.get("final") or {}
    final = {"answer": final_obj.get("answer"), "report": final_obj.get("report"), "status": final_obj.get("status"),
             "alternatives_at_end": out.get("candidates") or out.get("differential"), "unresolved": out.get("unresolved"),
             "native_status": "completed" if out else "failed",
             "operational_stop_category": ("explicit_unresolved_or_abstention" if final_obj.get("status") == "insufficient"
                                           else raw.get("stop_category")),
             "pending_requests": [], "failure": raw.get("errors") or None}
    calls = _model_calls(raw)
    resources = {"model_calls": len(calls), "external_requests_dispatched": len(raw.get("requests", [])),
                 "external_requests_denied": len(denied),
                 "unique_source_records_received": len({d["original_item_id"] for d in deliveries
                                                        if d.get("original_item_id") and d["arrival_type"] not in
                                                        {"initial", "all_upfront"}}),
                 "elapsed_s": raw.get("elapsed_s"), "final_simulated_clock": raw.get("final_clock"),
                 **_tokens(list(raw.get("model_calls") or []))}
    return {"events": raw.get("events", []), "requests": requests, "deliveries": deliveries, "snapshots": snapshots,
            "claims": [{"record_type": "not_applicable", "reason": "baseline has no claim store"}],
            "links": [{"record_type": "not_applicable", "reason": "baseline has no link store"}],
            "model_calls": calls, "final": final, "resources": resources,
            "errors": [{"error": e} for e in raw.get("errors", [])]}


def write_run_files(run_dir: Path, norm: dict[str, Any], stamp: dict[str, Any]) -> None:
    for name in ("events", "requests", "deliveries", "snapshots", "claims", "links", "model_calls", "errors"):
        C.write_jsonl(run_dir / f"{name}.jsonl", norm[name], **stamp)
    C.write_json(run_dir / "final_response.json", {**stamp, **norm["final"]})
    C.write_json(run_dir / "resources.json", {**stamp, **norm["resources"]})


def normalize_p(results_csv: Path, stdout_log: Path, initial: list[dict[str, str]]) -> dict[str, list | dict]:
    """The paper's own GoS code (arm P). Its retrieval and stopping are its own; the request
    and claim traces are kept natively in stdout.log (its LLM log), not re-derived here."""
    import csv
    import re
    rows = list(csv.DictReader(results_csv.open(newline="", encoding="utf-8")))
    row = rows[0] if rows else {}
    log = stdout_log.read_text(encoding="utf-8", errors="replace") if stdout_log.exists() else ""
    calls = len(re.findall(r"\[LLM-API\] Generation Completed", log))
    tot = re.search(r"Invoke times：(\d+) \| Input token nums：(\d+) \| Output token nums：(\d+)", log)
    reasks = re.search(r"malformed JSON re-asks: (\d+)", log)
    retrievals = len(re.findall(r"evidence_retriever|Here is the input query", log))
    answer = (row.get("prediction") or "").strip()
    final = {"answer": answer, "report": (row.get("report") or "").strip(),
             "native_status": "completed" if rows else "failed",
             "operational_stop_category": "explicit_final_answer" if answer else
             ("no_answer" if rows else "crashed_or_no_output"),
             "alternatives_at_end": "not_exposed: see the causal graph in stdout.log",
             "pending_requests": "not_applicable", "failure": None if rows else "no results row written"}
    resources = {"model_calls": calls, "model_calls_reported_total": int(tot.group(1)) if tot else None,
                 "prompt_tokens": int(tot.group(2)) if tot else None, "output_tokens": int(tot.group(3)) if tot else None,
                 "json_reasks": int(reasks.group(1)) if reasks else None,
                 "external_requests_dispatched": "not_applicable: P retrieves from the full test text with its own retriever",
                 "unique_source_records_received": "not_applicable"}
    na = lambda why: [{"record_type": "not_applicable", "reason": why}]
    return {"events": na("native trace in stdout.log"), "requests": na("P has no request/custodian interface"),
            "deliveries": [{"delivery_id": f"init:{i['item_id']}", "arrival_type": "initial",
                            "original_item_id": i["item_id"], "note": "P reads Case Information + Physical Examination "
                            "from the source CSV, and Diagnostic Tests through its retriever"} for i in initial],
            "snapshots": na("P's causal graph states are printed in stdout.log"), "claims": na("see stdout.log"),
            "links": na("see stdout.log"), "model_calls": na("per-call log in stdout.log"),
            "final": final, "resources": resources,
            "errors": [{"error": l} for l in log.splitlines() if "Traceback" in l or "Error" in l][:20]}
