"""The Graph-of-States Lead loop (``--lead-loop gos``).

One round: the Lead opens a question for the focus hypothesis; the Evidence Worker reads
the documents for it (and may ask the custodian for tests or records); the Assessor judges
each passage it finds. When that work has settled, the Specialist revises its confidence in
the hypotheses at the current level. Code then applies the fixed rules in ``cferp.belief``:
backtrack if an ancestor lost the lead, ask the Specialist to answer or refine when the
focus leads clearly with enough support, otherwise start another round. After the last
round the Specialist must answer.

The Specialist names the tests for each round. When the Assessor sends a test request back
for revision, the Specialist rewrites it once or drops it; a rewritten request is reviewed
again, and a second "revise" closes it as rejected. The round waits for that revision.

Each hypothesis is also a board claim, so the Evidence Worker and Assessor work on it as on
any claim. A pruned hypothesis is closed on the board and its open work stops.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, TYPE_CHECKING

from .belief import BeliefState
from .contracts import (InformationSlot, JobState, Need, NeedState, OutwardRequest, RequestDisposition, Role,
                        SlotState)

if TYPE_CHECKING:  # pragma: no cover
    from .workflow import Assignment, CFERPWorkflow

BELIEF_MODES = frozenset({"belief_start", "belief_plan", "belief_update", "belief_conclude", "belief_revise"})
REVISED_SUFFIX = ":v2"     # the one rewrite a test request may get
# A test request still on its way: under review, approved, sent, or sent with no reply yet.
_REQUEST_OPEN = {"assessor_review", "revision", "approved", "ready_to_send", "dispatch_pending",
                 "sent", "waiting_response"}
_REQUEST_WAITING = {"sent", "waiting_response"}
_BUSY = {JobState.QUEUED, JobState.RUNNING, JobState.AWAITING_ASSESSOR, JobState.NEEDS_REVISION,
         JobState.WAITING_EXTERNAL}


class GosLoop:
    def __init__(self, workflow: "CFERPWorkflow", *, gap: float = 0.3, min_support: int = 2,
                 max_rounds: int = 4, job_retries: int = 1) -> None:
        self.wf = workflow
        self.state = BeliefState(gap=gap, min_support=min_support, max_rounds=max_rounds)
        self.phase = "idle"   # idle | start | evidence | update | conclude | done
        self.round_need: str | None = None
        self.round_focus: str | None = None
        self.pending_job: str | None = None
        self.prediction: dict[str, Any] | None = None
        self.history: list[dict[str, Any]] = []
        self.job_retries = job_retries
        self._failures: Counter[str] = Counter()
        self.revise_jobs: dict[str, str] = {}   # Specialist revise job -> the request it rewrites
        self._test_why: dict[str, str] = {}     # request -> the Specialist's reason for it

    # --- jobs ------------------------------------------------------------------------
    def begin(self) -> None:
        self.phase = "start"
        self._queue("belief_start", "propose broad candidate causes for the reported incident")

    def _queue(self, mode: str, purpose: str, **context: Any) -> None:
        self.pending_job = self._new_job(mode, purpose, **context)

    def _new_job(self, mode: str, purpose: str, **context: Any) -> str:
        reported = tuple(cid for cid, c in self.wf.claims.items() if c.incident_status == "reported")
        assignment = self.wf._assignment(role=Role.SPECIALIST, owner_id="lead-belief", purpose=purpose,
                                         target_ids=reported, context={"mode": mode, **context},
                                         priority_tier=1)
        return assignment.assignment_id

    def payload(self, assignment: "Assignment") -> dict[str, Any]:
        """What the Specialist sees, built from the current board as the job starts."""
        wf, mode = self.wf, assignment.context["mode"]
        documents = [{"document": m.title or m.material_id, "text": (m.content or "")[:4000]}
                     for m in wf.materials.values() if m.content]
        if mode == "belief_start":
            return {"case_packet": wf.case_packet, "case_documents": documents}
        focus = self.state.focus()
        payload = {
            "case_packet": wf.case_packet,
            "level": self.state.level, "round": self.state.rounds + (mode == "belief_update"),
            "focus": focus.hypothesis_id if focus else None,
            "hypotheses": [{"id": h.hypothesis_id, "label": h.label, "level": h.level, "parent": h.parent_id,
                            "confidence": h.confidence, "why": h.why, "status": h.status}
                           for h in self.state.hypotheses.values()],
            "evidence": self._evidence(),
            "documents_read": [m.title or m.material_id for m in wf.materials.values()],
        }
        if mode == "belief_conclude":
            payload["must_answer"] = bool(assignment.context.get("must_answer"))
        if mode == "belief_revise":
            request_id = assignment.context["request_id"]
            payload.update({"request": self.wf.lead.requests[request_id].wording,
                            "why": self._test_why.get(request_id, ""),
                            "assessor_feedback": assignment.context.get("feedback", ""),
                            "assessor_suggested_wording": assignment.context.get("suggested", "")})
        if mode in {"belief_plan", "belief_update", "belief_conclude", "belief_revise"}:
            payload["test_results"] = self._tests_so_far()
            payload["other_documents"] = self._other_documents()
        if mode == "belief_plan":
            payload["tests_already_requested"] = [{"request": t["request"]} for t in payload["test_results"]]
        return payload

    # Characters of reply text shown per reply, and in all, newest replies first.
    REPLY_CHARS, ALL_REPLY_CHARS = 2500, 12000

    def _other_documents(self) -> list[dict[str, Any]]:
        """Every other document the case has received (with the incident, or unprompted),
        word for word and trimmed, newest first: the Specialist sees what arrived, not
        only replies to its own tests."""
        replies = {mid for rid in self.wf.lead.requests if rid.startswith("test:")
                   for mid in self.wf.request_responses.get(rid, ())}
        rows, budget = [], self.ALL_REPLY_CHARS
        for mid, material in reversed(list(self.wf.materials.items())):
            if mid in replies or not material.content:
                continue
            shown = material.content[:min(self.REPLY_CHARS, max(budget, 0))]
            budget -= len(shown)
            rows.append({"document": material.title or mid, "text": shown,
                         "trimmed": len(shown) < len(material.content)})
        return rows

    def _tests_so_far(self) -> list[dict[str, Any]]:
        """Every test requested so far, with the record holder's replies word for word
        (trimmed), so the Specialist sees what came back, not only the Assessor's
        judgments against the current hypotheses."""
        rows, budget = [], self.ALL_REPLY_CHARS
        tests = [(rid, r) for rid, r in self.wf.lead.requests.items() if rid.startswith("test:")]
        for rid, request in reversed(tests):
            replies = []
            for mid in self.wf.request_responses.get(rid, ()):
                material = self.wf.materials.get(mid)
                text = (material.content or "") if material else ""
                shown = text[:min(self.REPLY_CHARS, max(budget, 0))]
                budget -= len(shown)
                replies.append({"document": (material.title if material else "") or mid, "text": shown,
                                "trimmed": len(shown) < len(text)})
            rows.append({"request": request.wording, "state": request.state.value, "replies": replies})
        return list(reversed(rows))

    def _evidence(self) -> dict[str, Any]:
        titles = {mid: m.title or mid for mid, m in self.wf.materials.items()}
        rows, not_relevant = [], Counter()
        for a in self.wf.assessments.values():
            if a.claim_id not in self.state.hypotheses or a.status != "current":
                continue
            if a.effect.value == "not_relevant":
                not_relevant[a.claim_id] += 1
                continue
            rows.append({"hypothesis": a.claim_id, "document": titles.get(a.material_id, a.material_id),
                         "quote": a.exact_text[:600], "effect": a.effect.value, "reason": a.rationale[:300]})
        return {"judgments": rows, "passages_judged_not_relevant": dict(not_relevant)}

    # --- results -----------------------------------------------------------------------
    def submit(self, assignment_id: str, output: dict[str, Any]) -> None:
        assignment = self.wf.assignments[assignment_id]
        self.wf.lead.finish_work(assignment_id, state=JobState.RETURNED, result_ref=f"belief:{assignment_id}")
        mode = assignment.context["mode"]
        self.wf._event(f"belief:{assignment_id}", "belief_result", {"assignment_id": assignment_id,
                                                                     "mode": mode, "output": output})
        if mode == "belief_revise":
            self._revised(assignment_id, output)
            self.wf._queue_available()
            return
        self.pending_job = None
        if mode == "belief_start":
            for row in output["candidates"]:
                self._add(row, level=1, parent=None)
            self._open_round()
        elif mode == "belief_plan":
            self._request_tests(output["tests"])
        elif mode == "belief_update":
            for row in output["edits"]:
                self.state.set_confidence(row["id"], row["confidence"], row["why"])
            focus = self.state.focus()
            for row in output["new"]:
                self._add(row, level=self.state.level,
                          parent=focus.parent_id if focus else None)
            self._after_update()
        else:
            self._conclude(output, forced=bool(assignment.context.get("must_answer")))
        self.wf._queue_available()

    def failed(self, assignment: "Assignment", reason: str) -> None:
        """A belief job failed after its own re-ask. Send it once more; then fall back."""
        mode = assignment.context["mode"]
        if mode == "belief_revise":       # no second try: the request is closed as rejected
            request_id = self.revise_jobs.pop(assignment.assignment_id, assignment.context.get("request_id"))
            self._reject_request(request_id)
            self._record("revision_failed", request_id=request_id, note=reason)
            return
        self._failures[mode] += 1
        self.pending_job = None
        if self._failures[mode] <= self.job_retries:
            self._queue(mode, assignment.purpose, **{k: v for k, v in assignment.context.items() if k != "mode"})
            return
        if mode == "belief_plan":
            self._record("no_tests_planned", note=reason)
        elif mode == "belief_start":
            self.phase = "done"
            self.prediction = {"answer": "", "report": "", "by": "none",
                               "note": f"no hypotheses: the start task failed ({reason})"}
        elif mode == "belief_update":
            self._after_update(note=f"update failed, confidences unchanged ({reason})")
        else:
            self._fallback(f"conclude task failed ({reason})")

    # --- the loop ------------------------------------------------------------------------
    def _add(self, row: dict[str, Any], *, level: int, parent: str | None) -> None:
        from .workflow import Claim
        hid = row["id"]
        self.state.add(hid, row["label"], level, row["confidence"], parent, row["why"])
        if hid not in self.wf.claims:
            reported = tuple(cid for cid, c in self.wf.claims.items() if c.incident_status == "reported")
            self.wf.claims[hid] = Claim(hid, row["label"], f"gos:{hid}", "case_claim", "not_applicable",
                                        parent_claim_ids=(parent,) if parent else reported)

    def _supports(self, hypothesis_id: str) -> int:
        return len({a.material_id for a in self.wf.assessments.values()
                    if a.claim_id == hypothesis_id and a.status == "current" and a.effect.value == "supports"})

    def _open_round(self) -> None:
        focus = self.state.focus()
        if focus is None:
            self._fallback("no open hypothesis left")
            return
        if self.round_need and self.round_need in self.wf.lead.needs:
            need = self.wf.lead.needs[self.round_need]
            updates = {s.slot_id: (SlotState.SUPERSEDED, ()) for s in need.slots
                       if s.state in {SlotState.OPEN, SlotState.IN_PROCESS}}
            if updates:
                self.wf.lead.update_need_slots(need.need_id, updates)
        need_id = f"focus:{focus.hypothesis_id}:r{self.state.rounds + 1}"
        self.wf.lead.add_need(Need(need_id, "belief_focus", focus.hypothesis_id, (focus.hypothesis_id,), (
            InformationSlot(f"{need_id}:passages", f"Passages that bear on the hypothesis: {focus.label}"),)))
        self.round_need, self.round_focus, self.phase = need_id, focus.hypothesis_id, "evidence"
        self._record("round_opened", focus=focus.hypothesis_id)
        self._queue("belief_plan", "name tests that would confirm or rule out the focus hypothesis")

    def _request_tests(self, tests: list[dict[str, Any]]) -> None:
        """Each planned test becomes an outward request on the round's question. The
        Assessor reviews it like any request; the record holder's reply arrives as a
        document tied to the question, which the Evidence Worker then reads."""
        made = []
        for index, test in enumerate(tests):
            request_id = f"test:{self.round_focus}:r{self.state.rounds + 1}:{index + 1}"
            self._send_for_review(request_id, test["request"], test["why"])
            made.append({"request_id": request_id, "request": test["request"], "why": test["why"]})
        self._record("tests_requested", focus=self.round_focus, tests=made)

    def _send_for_review(self, request_id: str, wording: str, why: str) -> None:
        need = self.wf.lead.needs[self.round_need]
        request = OutwardRequest(request_id, (need.need_id,), (self.round_focus,),
                                 tuple(s.slot_id for s in need.slots), wording, "document_request",
                                 material_index_version=self.wf.lead.material_index_version,
                                 state=RequestDisposition.ASSESSOR_REVIEW)
        self.wf.lead.add_request(request)
        self._test_why[request_id] = why
        self.wf._assignment(
            role=Role.ASSESSOR, owner_id="assessor-pair:lead-belief",
            purpose="review a proposed outward information request",
            target_ids=(self.round_focus,), need_ids=(need.need_id,),
            dependencies=(self.round_focus, need.need_id),
            context={"task_kind": "request_review", "request": request, "existing_candidate_links": [],
                     "why_it_may_help": why}, priority_tier=2)

    # --- revisions ------------------------------------------------------------------------
    def request_revision(self, request_id: str, feedback: str, suggested: str) -> None:
        """The Assessor sent a test request back. The Specialist rewrites it once or drops
        it; a request that is already a rewrite is closed as rejected."""
        request = self.wf.lead.requests.get(request_id)
        if request is None:
            return
        if request_id.endswith(REVISED_SUFFIX) or self.phase != "evidence" \
                or self.round_need not in request.origin_ids:
            self._reject_request(request_id)
            self._record("revision_not_taken", request_id=request_id, feedback=feedback,
                         note="already revised once" if request_id.endswith(REVISED_SUFFIX) else "round has closed")
            return
        job = self._new_job("belief_revise", "rewrite or drop a test request the Assessor sent back",
                            request_id=request_id, feedback=feedback, suggested=suggested)
        self.revise_jobs[job] = request_id
        self._record("revision_requested", request_id=request_id, feedback=feedback)

    def _revised(self, assignment_id: str, output: dict[str, Any]) -> None:
        request_id = self.revise_jobs.pop(assignment_id, self.wf.assignments[assignment_id].context["request_id"])
        request = self.wf.lead.requests[request_id]
        if output["decision"] == "drop" or self.phase != "evidence" or self.round_need not in request.origin_ids:
            self._reject_request(request_id)
            self._record("revision_dropped", request_id=request_id,
                         note="" if output["decision"] == "drop" else "round has closed")
            return
        self.wf.lead.supersede_unsent_request(request_id, reason=f"replaced by {request_id}{REVISED_SUFFIX}")
        self._send_for_review(request_id + REVISED_SUFFIX, output["request"], output["why"])
        self._record("request_revised", request_id=request_id, new_request_id=request_id + REVISED_SUFFIX,
                     request=output["request"], why=output["why"])

    def _reject_request(self, request_id: str | None) -> None:
        request = self.wf.lead.requests.get(request_id) if request_id else None
        if request is not None and request.state == RequestDisposition.REVISION:
            self.wf.lead.apply_request_review(request_id, "reject")

    def round_settled(self, *, ignore_waiting: bool = False) -> bool:
        busy = _BUSY - ({JobState.WAITING_EXTERNAL} if ignore_waiting else set())
        open_states = _REQUEST_OPEN - (_REQUEST_WAITING if ignore_waiting else set())
        if self.revise_jobs:
            return False
        for rid, request in self.wf.lead.requests.items():
            # A request left in revision with no rewrite under way has no one to move it.
            if request.state == RequestDisposition.REVISION:
                continue
            if self.round_need in request.origin_ids and request.state.value in open_states \
                    and not self.wf.request_responses.get(rid):
                return False
        for wid, item in self.wf.lead.work.items():
            if item.role not in {Role.EVIDENCE_WORKER, Role.ASSESSOR}:
                continue
            serves = self.round_focus in item.target_ids or self.round_need in item.need_ids
            if serves and (item.state in busy or (item.state == JobState.STALE and not self.wf._was_reissued(wid))):
                return False
        return True

    def step(self) -> None:
        """Called whenever the Lead requeues work: close the round once its work settles."""
        if self.phase == "evidence" and self.pending_job is None and self.round_settled():
            self._ask_update()

    def release_stuck(self) -> bool:
        """Nothing else can happen (outside replies will not come): close the round anyway."""
        if self.phase == "evidence" and self.pending_job is None and self.round_settled(ignore_waiting=True):
            self._record("round_closed_with_replies_outstanding")
            self._ask_update()
            return True
        return False

    def _ask_update(self) -> None:
        self.phase = "update"
        self._queue("belief_update", "revise confidence in the hypotheses after the evidence round")

    def _after_update(self, note: str = "") -> None:
        self.state.rounds += 1
        before = self.state.level
        backtracked = self.state.check_backtrack()
        if backtracked is not None:
            self._close_pruned()
        focus = self.state.focus()
        supports = self._supports(focus.hypothesis_id) if focus else 0
        self._record("updated", note=note, backtracked_to=backtracked, from_level=before,
                     focus=focus.hypothesis_id if focus else None, supports=supports, gap=self.state.lead_gap())
        if focus is None:
            self._fallback("no open hypothesis left")
        elif self.state.out_of_rounds():
            self.phase = "conclude"
            self._queue("belief_conclude", "answer with the best-supported hypothesis (last round)", must_answer=True)
        elif self.state.drill_ready(supports):
            self.phase = "conclude"
            self._queue("belief_conclude", "answer with the focus hypothesis or refine it", must_answer=False)
        else:
            self._open_round()

    def _conclude(self, output: dict[str, Any], *, forced: bool) -> None:
        focus = self.state.focus()
        if output["decision"] == "answer":
            self.prediction = {"answer": output["answer"], "report": output["report"], "by": "model",
                               "hypothesis_id": focus.hypothesis_id if focus else None,
                               "level": self.state.level, "confidence": focus.confidence if focus else None,
                               "forced": forced}
            self._finish()
            return
        for row in output["candidates"]:
            self._add(row, level=self.state.level + 1, parent=focus.hypothesis_id)
        self.state.level += 1
        self._record("refined", parent=focus.hypothesis_id, children=[r["id"] for r in output["candidates"]])
        self._open_round()

    def _fallback(self, reason: str) -> None:
        focus = self.state.focus()
        self.prediction = {"answer": focus.label if focus else "", "report": "", "by": "fallback",
                           "hypothesis_id": focus.hypothesis_id if focus else None, "level": self.state.level,
                           "confidence": focus.confidence if focus else None, "note": reason}
        self._finish()

    def _finish(self) -> None:
        self.phase = "done"
        self._record("concluded", prediction=self.prediction)
        for need in tuple(self.wf.lead.needs.values()):
            if need.state in {NeedState.RESOLVED, NeedState.RESOLVED_BY_MATERIAL,
                              NeedState.SUPERSEDED, NeedState.REJECTED}:
                continue
            updates = {s.slot_id: (SlotState.SUPERSEDED, ()) for s in need.slots
                       if s.state in {SlotState.OPEN, SlotState.IN_PROCESS}}
            if updates:
                self.wf.lead.update_need_slots(need.need_id, updates)

    def _close_pruned(self) -> None:
        pruned = [h.hypothesis_id for h in self.state.hypotheses.values()
                  if h.status == "pruned" and self.wf.claim_standing.get(h.hypothesis_id, {}).get("state") != "withdrawn"]
        for hid in pruned:
            self.wf.claim_standing[hid] = {"state": "withdrawn", "action": "backtrack",
                                           "reason": self.state.hypotheses[hid].pruned_reason}
        if pruned:
            self.wf._retire_work_for(pruned, "pruned by backtracking")

    def _record(self, event: str, **detail: Any) -> None:
        self.history.append({"event": event, "round": self.state.rounds, "level": self.state.level,
                             "confidences": {h.hypothesis_id: h.confidence for h in self.state.hypotheses.values()
                                             if h.status == "open"}, **detail})

    def report(self) -> dict[str, Any]:
        return {"phase": self.phase, "prediction": self.prediction, "history": self.history,
                "settings": {"gap": self.state.gap, "min_support": self.state.min_support,
                             "max_rounds": self.state.max_rounds},
                **self.state.snapshot()}
