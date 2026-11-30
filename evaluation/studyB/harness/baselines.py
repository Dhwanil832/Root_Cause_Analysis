"""B0 (initial only), B1 (all permitted records up front) and B2 (thin sequential
request loop) for RCA-GOS-EXP-01 v2.0.

B2 is deliberately thin: one model, one transcript, no graph, no verifier, no hints. It
uses the frozen custodian class with the case's own holdings file and policy, a fresh
state per run, and the same reply texts the native driver gives B3. Bookkeeping caps
(locked): at most 3 requests per round, 4 rounds, 12 dispatched requests; one final
call if the model has not finished.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import common as C

_CANDIDATE = {"type": "object", "additionalProperties": False,
              "required": ["explanation", "evidence_item_ids", "uncertainty"],
              "properties": {"explanation": {"type": "string"},
                             "evidence_item_ids": {"type": "array", "items": {"type": "string"}},
                             "uncertainty": {"type": "string"}}}
_FINAL = {"type": "object", "additionalProperties": False, "required": ["status", "answer", "report"],
          "properties": {"status": {"enum": ["answer", "insufficient"]},
                         "answer": {"type": "string"}, "report": {"type": "string"}}}
ANSWER_SCHEMA = {"type": "object", "additionalProperties": False,
                 "required": ["candidates", "unresolved", "final"],
                 "properties": {"candidates": {"type": "array", "items": _CANDIDATE},
                                "unresolved": {"type": "array", "items": {"type": "string"}},
                                "final": _FINAL}}
STEP_SCHEMA = {"type": "object", "additionalProperties": False,
               "required": ["differential", "action", "requests", "final"],
               "properties": {"differential": {"type": "array", "items": _CANDIDATE},
                              "action": {"enum": ["request", "finish"]},
                              "requests": {"type": "array", "items": {
                                  "type": "object", "additionalProperties": False, "required": ["request", "why"],
                                  "properties": {"request": {"type": "string"}, "why": {"type": "string"}}}},
                              "final": _FINAL}}
SCHEMAS = {"b0_answer": ANSWER_SCHEMA, "b1_answer": ANSWER_SCHEMA, "b2_step": STEP_SCHEMA,
           "b2_final": ANSWER_SCHEMA}

ANSWER_FORMAT = (' Return JSON: {"candidates": [{"explanation", "evidence_item_ids", "uncertainty"}], '
                 '"unresolved": [...], "final": {"status": "answer" or "insufficient", "answer", "report"}}. '
                 'The answer names the best-supported explanation in a few words; the report is one '
                 'paragraph citing item ids. Use status "insufficient" with an empty answer if the '
                 'material does not support a conclusion.')
B0_SYSTEM = C.TASK_SPEC + " Only the initial material is available; no further records can be obtained." + ANSWER_FORMAT
B1_SYSTEM = C.TASK_SPEC + " All the case records available to you are supplied below." + ANSWER_FORMAT
B2_SYSTEM = C.TASK_SPEC + (
    " You can ask the case's record holder for named examinations, tests or records. A request is "
    "answered with the matching records the holder has, or with a note that no matching record is "
    "held, which is not proof that it does not exist. Records may also arrive without being asked "
    "for. Each turn, give your current differential, then either set action to \"request\" and list "
    "up to requests_left_this_turn requests (each a named item and why it would help), or set action "
    "to \"finish\" and give your conclusion in final. Leave final with an empty answer and report "
    "while you are still requesting. Return JSON: {\"differential\": [{\"explanation\", "
    "\"evidence_item_ids\", \"uncertainty\"}], \"action\", \"requests\": [{\"request\", \"why\"}], "
    "\"final\": {\"status\", \"answer\", \"report\"}}.")
B2_FINAL_SYSTEM = C.TASK_SPEC + " No more records can be requested; give your conclusion now." + ANSWER_FORMAT

NO_RECORD = ("Synthetic custodian response: no matching record is held for this request. This is a "
             "simulated search result, not proof that the requested record does not exist.")
MAX_PER_ROUND, MAX_ROUNDS, MAX_REQUESTS = 3, 4, 12


def _ask(client, task, system, payload):
    try:
        return client.ask(task, system, payload), None
    except Exception as exc:  # a model failure is an operational outcome, not a crash
        return None, {"task": task, "type": type(exc).__name__, "message": str(exc)}


def run_single(arm: str, case_path: Path) -> dict[str, Any]:
    case = C.load_case(case_path)
    client = C.model_client(SCHEMAS)
    payload = {"initial_material": C.initial_items(case)}
    if arm == "B1":
        payload["case_records"] = list(C.held_items(case).values())
    task, system = ("b1_answer", B1_SYSTEM) if arm == "B1" else ("b0_answer", B0_SYSTEM)
    with C.Timer() as t:
        out, err = _ask(client, task, system, payload)
    return {"arm": arm, "case_id": case["case_id"], "output": out, "errors": [err] if err else [],
            "payload_chars": len(json.dumps(payload, ensure_ascii=False)),
            "upfront_item_ids": [r["item_id"] for r in payload.get("case_records", [])],
            "elapsed_s": t.elapsed_s, "started": t.started, "ended": t.ended,
            "stop_category": "explicit_final_answer" if out else "provider_error", **C.client_log(client)}


def run_b2(case_path: Path, holdings_path: Path) -> dict[str, Any]:
    from orchestration.custodian import Custodian, RequestView
    case = C.load_case(case_path)
    held = C.held_items(case)
    custodian = Custodian.from_file(holdings_path)
    client = C.model_client(SCHEMAS)
    clock, received, requests, events, errors, checkpoints = 0, [], [], [], [], []
    open_ids: list[str] = []

    def log(kind, **kw):
        events.append({"event_type": kind, "simulated_clock": clock, **kw})

    def apply(actions):
        for a in actions:
            rid = a.get("request_id")
            if a["kind"] == "documents":
                for i in a["item_ids"]:
                    received.append({"item_id": i, "text": held[i]["text"], "delivery": a["stance"] == "off_topic"
                                     and "off_topic" or "requested", "in_reply_to": rid})
                log("custodian_reply", request_id=rid, source_item_ids=a["item_ids"], stance=a["stance"])
            elif a["kind"] == "statement":
                received.append({"item_id": f"statement-{rid}", "text": a["text"], "delivery": "statement",
                                 "in_reply_to": rid})
                log("custodian_statement", request_id=rid, statement_id=a["statement_id"])
            elif a["kind"] == "no_record":
                received.append({"item_id": f"no-record-{rid}", "text": NO_RECORD, "delivery": "no_record",
                                 "in_reply_to": rid})
                log("custodian_no_match", request_id=rid)
            elif a["kind"] == "unprompted":
                for i in a["item_ids"]:
                    received.append({"item_id": i, "text": held[i]["text"], "delivery": "unsolicited",
                                     "in_reply_to": None})
                log("unprompted_arrival", source_item_ids=a["item_ids"])
            if rid:
                for r in requests:
                    if r["request_id"] == rid:
                        r["reply"] = a["kind"] if a["kind"] != "documents" else {"documents": a["item_ids"],
                                                                                   "stance": a["stance"]}
                if rid in open_ids:
                    open_ids.remove(rid)

    def views():
        return [RequestView(r["request_id"], r["request"]) for r in requests if r["request_id"] in open_ids]

    def settle():
        """Advance the custodian until every open request has a reply (clock jumps when idle)."""
        nonlocal clock
        apply(custodian.step(clock, views()))
        while open_ids:
            due = custodian.next_due(clock, views())
            if due is None:
                break
            clock = max(clock + 1, due)
            apply(custodian.step(clock, views()))

    final, stop = None, None
    with C.Timer() as t:
        for rnd in range(1, MAX_ROUNDS + 1):
            left = MAX_REQUESTS - len(requests)
            payload = {"initial_material": C.initial_items(case), "records_received": received,
                       "requests_so_far": [{k: r[k] for k in ("request_id", "request", "reply")} for r in requests],
                       "turn": rnd, "turns_left_after_this": MAX_ROUNDS - rnd,
                       "requests_left_this_turn": min(MAX_PER_ROUND, left), "requests_left_in_total": left}
            out, err = _ask(client, "b2_step", B2_SYSTEM, payload)
            clock += 1
            if err:
                errors.append(err)
                stop = "provider_error_or_invalid_reply"
                break
            checkpoints.append({"turn": rnd, "simulated_clock": clock, "differential": out["differential"],
                                "action": out["action"], "records_seen": [r["item_id"] for r in received]})
            log("b2_decision", turn=rnd, action=out["action"])
            if out["action"] == "finish":
                final, stop = out, "explicit_final_answer"
                break
            asked = out["requests"]
            allowed = asked[:min(MAX_PER_ROUND, left)]
            for i, row in enumerate(asked):
                rid = f"b2:r{rnd}:{i + 1}"
                if row in allowed and len(requests) < MAX_REQUESTS:
                    requests.append({"request_id": rid, "request": row["request"], "why": row["why"],
                                     "turn": rnd, "dispatched_clock": clock, "reply": None, "status": "dispatched"})
                    open_ids.append(rid)
                    log("request_dispatched", request_id=rid, raw_wording=row["request"])
                else:
                    log("request_denied_cap", request_id=rid, raw_wording=row["request"])
            if not allowed:
                log("no_requests_made", turn=rnd)
            settle()
        if final is None and stop is None:
            out, err = _ask(client, "b2_final", B2_FINAL_SYSTEM,
                            {"initial_material": C.initial_items(case), "records_received": received,
                             "requests_so_far": [{k: r[k] for k in ("request_id", "request", "reply")}
                                                 for r in requests]})
            clock += 1
            if err:
                errors.append(err)
                stop = "provider_error_or_invalid_reply"
            else:
                final, stop = out, "round_cap_then_final_answer"
    return {"arm": "B2", "case_id": case["case_id"], "output": final, "stop_category": stop, "errors": errors,
            "requests": requests, "received": received, "events": events, "checkpoints": checkpoints,
            "final_clock": clock, "custodian_delivered": sorted(custodian.delivered),
            "elapsed_s": t.elapsed_s, "started": t.started, "ended": t.ended, **C.client_log(client)}
