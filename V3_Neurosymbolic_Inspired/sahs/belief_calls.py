"""The Specialist's three model tasks in the Graph-of-States Lead loop.

- start: broad candidate causes for the reported incident, each with a confidence.
- update: after an evidence round, a confidence and reason for each open hypothesis at
  the current level, and at most a few new ones at that level.
- conclude: answer with the focus hypothesis, or refine it into finer children.
- revise: rewrite a test request the Assessor sent back for revision, or drop it.

The model makes every judgment. Code checks only IDs, counts, text lengths and that each
confidence is a number from 0 to 1. A reply that fails a check is shown back to the model
with the reason and asked once more (the same re-ask the Assessor and the proposal call use).
"""
from __future__ import annotations

from typing import Any, Callable

START_TASK, PLAN_TASK, UPDATE_TASK, CONCLUDE_TASK = "belief_start", "belief_plan", "belief_update", "belief_conclude"
REVISE_TASK = "belief_revise"

_CANDIDATE = {
    "type": "object", "additionalProperties": False,
    "required": ["id", "label", "confidence", "why"],
    "properties": {"id": {"type": "string"}, "label": {"type": "string"},
                   "confidence": {"type": "number"}, "why": {"type": "string"}},
}
BELIEF_TASK_SCHEMAS: dict[str, dict[str, Any]] = {
    START_TASK: {"type": "object", "additionalProperties": False, "required": ["candidates"],
                 "properties": {"candidates": {"type": "array", "items": _CANDIDATE}}},
    PLAN_TASK: {"type": "object", "additionalProperties": False, "required": ["tests"],
                "properties": {"tests": {"type": "array", "items": {
                    "type": "object", "additionalProperties": False, "required": ["request", "why"],
                    "properties": {"request": {"type": "string"}, "why": {"type": "string"}}}}}},
    UPDATE_TASK: {"type": "object", "additionalProperties": False, "required": ["edits", "new"],
                  "properties": {
                      "edits": {"type": "array", "items": {
                          "type": "object", "additionalProperties": False,
                          "required": ["id", "confidence", "why"],
                          "properties": {"id": {"type": "string"}, "confidence": {"type": "number"},
                                         "why": {"type": "string"}}}},
                      "new": {"type": "array", "items": _CANDIDATE}}},
    CONCLUDE_TASK: {"type": "object", "additionalProperties": False,
                    "required": ["decision", "answer", "report", "candidates"],
                    "properties": {"decision": {"enum": ["answer", "refine"]},
                                   "answer": {"type": "string"}, "report": {"type": "string"},
                                   "candidates": {"type": "array", "items": _CANDIDATE}}},
    REVISE_TASK: {"type": "object", "additionalProperties": False, "required": ["decision", "request", "why"],
                  "properties": {"decision": {"enum": ["revise", "drop"]},
                                 "request": {"type": "string"}, "why": {"type": "string"}}},
}

_ROLE = ("You are the specialist in an investigation that looks for the root cause of a "
         "reported incident. You reason from the case material supplied; you never invent "
         "findings that are not in it.")

START_SYSTEM = _ROLE + """
Read the case packet and the case documents. List the broad candidate causes that could
explain the reported incident, as distinct categories at the same coarse level (for
example a body system, a mechanism class, or a failing subsystem), covering the plausible
range rather than variations of one idea. Give 2 to 4 candidates. For each give a short id,
a label of a few words, a confidence from 0 to 1 that it is the cause given what is known
now, and a one-sentence reason. Return JSON: {"candidates": [{"id", "label", "confidence", "why"}]}."""

PLAN_SYSTEM = _ROLE + """
A new evidence round starts for the focus hypothesis. Name up to 3 specific tests,
measurements, inspections or records about this case that would most help confirm or rule
out the focus, preferring ones that tell it apart from the other open hypotheses. Each must
be a concrete item the case's record holder could supply, such as a named laboratory test,
an imaging study, a monitoring recording, or an inspection or maintenance record. Do not
repeat anything in tests_already_requested. test_results holds the replies to earlier
tests word for word, and other_documents every other document the case has received;
let them guide what to ask next. If nothing more would help, return
an empty list. Return JSON: {"tests": [{"request", "why"}]}."""

UPDATE_SYSTEM = _ROLE + """
An evidence round has finished for the focus hypothesis. The evidence list holds the
assessor's checked judgments: each quotes a passage from a case document and says whether
it supports, contradicts or weakens a hypothesis, or is only consistent with it. Revise your
confidence in the open hypotheses in the light of all the evidence so
far, from 0 to 1, with a one-sentence reason that names the evidence. Give an edit for every
open hypothesis, including the broader ones above the current level. A contradicted
hypothesis should drop; one with clear support should rise. test_results holds the record
holder's replies to the tests requested so far, word for word, and other_documents every
other document the case has received; read them yourself, since a finding can matter for a
cause none of the open hypotheses covers. If the evidence or a test
result points to a cause at this level that is not yet listed, add it under new (at most 2)
with a confidence that reflects that result; otherwise leave new empty.
Return JSON: {"edits": [{"id", "confidence", "why"}], "new": [{"id", "label", "confidence", "why"}]}."""

CONCLUDE_SYSTEM = _ROLE + """
The focus hypothesis now leads the others at its level and has supporting evidence. Decide
whether it is specific enough to answer the case: a specific cause someone could act on,
not only a body system or a broad category. If it is, set decision to answer, give the
answer in a few words and a report of one paragraph that cites the evidence; leave
candidates empty. If it is too broad, set decision to refine and give 2 to 4 more specific
causes within it (id, label, confidence, why); leave answer and report empty. When
must_answer is true, you must answer with the best-supported hypothesis you have.
Return JSON: {"decision", "answer", "report", "candidates"}."""

REVISE_SYSTEM = _ROLE + """
Every test request is reviewed by the assessor before it goes to the case's record holder.
The assessor sent one of your requests back for revision: request is your wording, why is
your reason, assessor_feedback says what to change, and assessor_suggested_wording is its
own rewrite when it gave one. Decide whether the test is still worth asking for. If it is,
set decision to revise and give a rewritten request that answers the feedback while still
asking for the information you need, with a one-sentence why; you may use or adapt the
suggested wording. If the feedback shows the test would not help, set decision to drop and
leave request and why empty. test_results and other_documents show what the case already
holds. Return JSON: {"decision", "request", "why"}."""


class BeliefOutputError(ValueError):
    """A belief-task reply that breaks a bookkeeping check."""


class BeliefSpecialist:
    """Runs the three belief tasks against a model with ``ask(task, system, payload)``."""

    def __init__(self, model: Any, *, output_retries: int = 1) -> None:
        if not callable(getattr(model, "ask", None)):
            raise TypeError("model must expose ask(task, system, payload)")
        self.model, self.output_retries = model, output_retries
        self.refused: list[dict[str, str]] = []

    def start(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._ask(START_TASK, START_SYSTEM, payload, check_start)

    def plan(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._ask(PLAN_TASK, PLAN_SYSTEM, payload, check_plan)

    def update(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._ask(UPDATE_TASK, UPDATE_SYSTEM, payload, check_update)

    def conclude(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._ask(CONCLUDE_TASK, CONCLUDE_SYSTEM, payload, check_conclude)

    def revise(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._ask(REVISE_TASK, REVISE_SYSTEM, payload, check_revise)

    def _ask(self, task: str, system: str, payload: dict[str, Any],
             check: Callable[[Any, dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        reasons: list[str] = []
        request = payload
        while True:
            raw = self.model.ask(task, system, request)
            try:
                return check(raw, payload)
            except BeliefOutputError as exc:
                reasons.append(str(exc))
                self.refused.append({"task": task, "reason": str(exc)})
                if len(reasons) > self.output_retries:
                    raise BeliefOutputError(
                        f"{reasons[-1]}" + (f" (refused on {len(reasons)} replies; earlier: "
                                            + "; ".join(reasons[:-1]) + ")" if len(reasons) > 1 else ""))
                request = {**payload, "previous_response_rejected": {
                    "reason": str(exc), "previous_reply": raw,
                    "instruction": "Return one corrected JSON object that follows the task instructions."}}


# --- checks: bookkeeping only ------------------------------------------------------

def _obj(raw: Any, keys: set[str]) -> dict[str, Any]:
    if not isinstance(raw, dict) or not keys <= set(raw):
        raise BeliefOutputError(f"reply must be a JSON object with {sorted(keys)}")
    return raw


def _text(value: Any, name: str, limit: int, *, empty: bool = False) -> str:
    if not isinstance(value, str) or (not empty and not value.strip()):
        raise BeliefOutputError(f"{name} must be {'' if empty else 'non-empty '}text")
    if len(value) > limit:
        raise BeliefOutputError(f"{name} is longer than {limit} characters")
    return value.strip()


def _confidence(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        raise BeliefOutputError(f"{name} confidence must be a number from 0 to 1")
    return float(value)


def _candidates(rows: Any, *, low: int, high: int, taken: set[str]) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or not low <= len(rows) <= high:
        raise BeliefOutputError(f"give {low} to {high} candidates; this reply has "
                                f"{len(rows) if isinstance(rows, list) else 'none'}")
    out, seen = [], set(taken)
    for row in rows:
        row = _obj(row, {"id", "label", "confidence", "why"})
        cid = _text(row["id"], "candidate id", 80)
        if cid in seen:
            raise BeliefOutputError(f"candidate id {cid} is used twice or already exists")
        seen.add(cid)
        out.append({"id": cid, "label": _text(row["label"], "label", 200),
                    "confidence": _confidence(row["confidence"], cid), "why": _text(row["why"], "why", 600)})
    return out


def check_start(raw: Any, payload: dict[str, Any]) -> dict[str, Any]:
    raw = _obj(raw, {"candidates"})
    return {"candidates": _candidates(raw["candidates"], low=2, high=4, taken=set())}


def check_plan(raw: Any, payload: dict[str, Any]) -> dict[str, Any]:
    raw = _obj(raw, {"tests"})
    if not isinstance(raw["tests"], list) or len(raw["tests"]) > 3:
        raise BeliefOutputError("give at most 3 tests")
    asked = {str(t.get("request", "")).strip().casefold() for t in payload.get("tests_already_requested", ())}
    tests, seen = [], set()
    for row in raw["tests"]:
        row = _obj(row, {"request", "why"})
        request = _text(row["request"], "test request", 400)
        if request.casefold() in asked or request.casefold() in seen:
            raise BeliefOutputError(f"test already requested: {request}")
        seen.add(request.casefold())
        tests.append({"request": request, "why": _text(row["why"], "why", 400)})
    return {"tests": tests}


def check_update(raw: Any, payload: dict[str, Any]) -> dict[str, Any]:
    raw = _obj(raw, {"edits", "new"})
    open_ids = {h["id"] for h in payload.get("hypotheses", ()) if h.get("status") == "open"}
    edits, seen = [], set()
    if not isinstance(raw["edits"], list):
        raise BeliefOutputError("edits must be a list")
    for row in raw["edits"]:
        row = _obj(row, {"id", "confidence", "why"})
        hid = _text(row["id"], "edit id", 80)
        if hid not in open_ids or hid in seen:
            raise BeliefOutputError(f"edit {hid} must name an open hypothesis, once")
        seen.add(hid)
        edits.append({"id": hid, "confidence": _confidence(row["confidence"], hid),
                      "why": _text(row["why"], "why", 600)})
    missing = sorted(open_ids - seen)
    if missing:
        raise BeliefOutputError("give a confidence for every open hypothesis; missing: "
                                + ", ".join(missing))
    new = _candidates(raw["new"], low=0, high=2, taken=set(h["id"] for h in payload.get("hypotheses", ())))
    return {"edits": edits, "new": new}


def check_conclude(raw: Any, payload: dict[str, Any]) -> dict[str, Any]:
    raw = _obj(raw, {"decision", "answer", "report", "candidates"})
    decision = raw["decision"]
    if decision not in {"answer", "refine"}:
        raise BeliefOutputError("decision must be answer or refine")
    if decision == "refine" and payload.get("must_answer"):
        raise BeliefOutputError("must_answer is true: answer with the best-supported hypothesis, do not refine")
    if decision == "answer":
        return {"decision": "answer", "answer": _text(raw["answer"], "answer", 300),
                "report": _text(raw["report"], "report", 4000), "candidates": []}
    taken = set(h["id"] for h in payload.get("hypotheses", ()))
    return {"decision": "refine", "answer": "", "report": "",
            "candidates": _candidates(raw["candidates"], low=2, high=4, taken=taken)}


def check_revise(raw: Any, payload: dict[str, Any]) -> dict[str, Any]:
    raw = _obj(raw, {"decision", "request", "why"})
    if raw["decision"] not in {"revise", "drop"}:
        raise BeliefOutputError("decision must be revise or drop")
    if raw["decision"] == "drop":
        return {"decision": "drop", "request": "", "why": ""}
    request = _text(raw["request"], "request", 400)
    if request.casefold() == str(payload.get("request", "")).strip().casefold():
        raise BeliefOutputError("the revised request is the same as the original; change it or drop it")
    return {"decision": "revise", "request": request, "why": _text(raw["why"], "why", 400)}
