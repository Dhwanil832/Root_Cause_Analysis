"""The Lead's loop: it books the Specialist's keep / narrow / withdraw decisions, reviews
each claim once per evidence round, keeps a limit on open hypotheses, refreshes a job as
it starts, and sends a failed first Specialist job once more."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from cferp import RoleResult
from cferp.contracts import JobState, Role, SlotState
from cferp.integration import sahs_assignment_from_cferp, sahs_result_to_cferp
from cferp.workflow import REVISIT_PURPOSE, CFERPWorkflow, MaterialRecord
from tests.test_cferp_scheduling import _evidence_round
from tests.test_cferp_workflow import setup_workflow


def reviews(wf, *states):
    return [a for a in wf.assignments.values() if a.role == Role.SPECIALIST and a.purpose == REVISIT_PURPOSE
            and (not states or wf.lead.work[a.assignment_id].state in states)]


def submit_specialist(wf, assignment, result_id, payload):
    if wf.lead.work[assignment.assignment_id].state == JobState.QUEUED:
        wf.start_assignment(assignment.assignment_id)
    assignment = wf.assignments[assignment.assignment_id]
    return wf.submit_specialist_result(RoleResult(result_id, assignment.assignment_id, Role.SPECIALIST,
                                                  assignment.manifest, payload))


def decision(action, pid="H1", replacements=(), reason="the evidence says so"):
    return {"proposition_id": pid, "action": action, "replacement_ids": list(replacements),
            "annotation_ids": ["a1"], "reason": reason}


class Setup(unittest.TestCase):
    def setUp(self):
        self.wf, specialist = setup_workflow()
        _evidence_round(self.wf, specialist, need_id="N1", slot_id="s1", passage_id="p1",
                        start=0, end=51, result_id="1")
        self.review, = reviews(self.wf, JobState.QUEUED)


class ClaimDecisions(Setup):
    def test_withdraw_closes_the_claim_and_stops_its_work(self):
        other = next(a for a in self.wf.assignments.values() if a.owner_id == "other")
        submit_specialist(self.wf, other, "SR-x", {"needs": [{"need_id": "N9", "target_ids": ["H1"],
                                                              "slots": [{"slot_id": "s9", "description": "more"}]}]})
        search = next(a for a in self.wf.assignments.values() if "N9" in a.need_ids)
        self.assertEqual(self.wf.lead.work[search.assignment_id].state, JobState.QUEUED)

        submit_specialist(self.wf, self.review, "SR-r", {"claim_decisions": [decision("withdraw")]})

        self.assertEqual(self.wf.claim_standing["H1"]["state"], "withdrawn")
        self.assertFalse(self.wf.claim_is_live("H1"))
        self.assertEqual(self.wf.lead.work[search.assignment_id].state, JobState.SUPERSEDED)
        self.assertTrue(all(slot.state == SlotState.SUPERSEDED for slot in self.wf.lead.needs["N9"].slots))
        self.assertTrue(any(e.kind == "claim_decision" for e in self.wf.lead.events))
        self.assertEqual(self.wf.current_result()["claim_standing"]["H1"]["reason"], "the evidence says so")

    def test_closing_a_claim_leaves_a_partly_answered_request_alone_and_never_raises(self):
        from dataclasses import replace as dc_replace
        from cferp.contracts import OutwardRequest, RequestDisposition
        for state in RequestDisposition:
            wf, specialist = setup_workflow()
            _evidence_round(wf, specialist, need_id="N1", slot_id="s1", passage_id="p1",
                            start=0, end=51, result_id="1")
            wf.lead._requests["R1"] = OutwardRequest("R1", ("N1",), ("H1",), ("s1",), "Send logs", "document_request",
                                                     state=state)
            wf._retire_work_for(["H1"], "test")  # must not raise for any state
        partly = wf.lead.requests["R1"]
        wf.lead._requests["R1"] = dc_replace(partly, state=RequestDisposition.PARTIALLY_ANSWERED)
        wf._retire_work_for(["H1"], "test")
        self.assertEqual(wf.lead.requests["R1"].state, RequestDisposition.PARTIALLY_ANSWERED)

    def test_narrow_replaces_the_claim_with_the_narrower_one(self):
        submit_specialist(self.wf, self.review, "SR-r", {
            "claims": [{"claim_id": "H1n", "text": "A valve leaked a little", "branch_id": "B1",
                        "kind": "incident_event", "parent_claim_ids": ["H1"]}],
            "claim_decisions": [decision("narrow", replacements=("H1n",))]})
        self.assertEqual(self.wf.claim_standing["H1"]["state"], "replaced")
        self.assertEqual(self.wf.claim_standing["H1"]["replacement_ids"], ("H1n",))
        self.assertTrue(self.wf.claim_is_live("H1n"))

    def test_keep_leaves_the_claim_open(self):
        submit_specialist(self.wf, self.review, "SR-r", {"claim_decisions": [decision("keep")]})
        self.assertEqual(self.wf.claim_standing["H1"]["state"], "open")
        self.assertTrue(self.wf.claim_is_live("H1"))

    def test_a_reported_incident_claim_is_never_closed(self):
        submit_specialist(self.wf, self.review, "SR-r", {"claim_decisions": [decision("withdraw", pid="H0")]})
        self.assertTrue(self.wf.claim_is_live("H0"))

    def test_a_closed_claim_is_not_reopened_by_a_later_keep(self):
        submit_specialist(self.wf, self.review, "SR-r", {"claim_decisions": [decision("withdraw")]})
        later = self.wf._assignment(role=Role.SPECIALIST, owner_id="lead-routed", purpose="x",
                                    target_ids=("H1",), context={"mode": "revision"})
        submit_specialist(self.wf, later, "SR-r2", {"claim_decisions": [decision("keep")]})
        self.assertEqual(self.wf.claim_standing["H1"]["state"], "withdrawn")

    def test_the_adapter_passes_the_decisions_to_the_lead(self):
        from sahs.engine_contracts import ClaimRevision
        typed = sahs_assignment_from_cferp(self.review, self.wf)
        result = SimpleNamespace(assignment_id=self.review.assignment_id, case_snapshot_id=typed.case_snapshot_id,
                                 board_version=typed.board_version, status="no_op",
                                 graph_delta=SimpleNamespace(propositions=(), rules=()), candidates=(),
                                 information_gaps=(), clarification_items=(),
                                 claim_revisions=(ClaimRevision("H1", "withdraw", (), ("a1",), "no"),))
        payload = sahs_result_to_cferp(result, self.review).payload
        self.assertEqual(payload["claim_decisions"][0]["action"], "withdraw")


class OneReviewPerRound(unittest.TestCase):
    def test_no_review_while_the_claims_work_is_running_then_one_with_all_results(self):
        wf, specialist = setup_workflow()
        _evidence_round(wf, specialist, need_id="N1", slot_id="s1", passage_id="p1",
                        start=0, end=51, result_id="1")
        first, = reviews(wf, JobState.QUEUED)
        self.assertEqual(len(first.context["assessor_annotations"]), 1)
        other = next(a for a in wf.assignments.values() if a.owner_id == "other")
        _evidence_round(wf, other, need_id="N2", slot_id="s2", passage_id="p2",
                        start=0, end=20, result_id="2")
        live = reviews(wf, JobState.QUEUED)
        self.assertEqual(len(live), 1)
        self.assertEqual(len(live[0].context["assessor_annotations"]), 2)

    def test_a_claim_with_a_search_still_queued_waits_for_it(self):
        wf, specialist = setup_workflow()
        wf.start_assignment(specialist.assignment_id)
        specialist = wf.assignments[specialist.assignment_id]
        wf.submit_specialist_result(RoleResult("SR-1", specialist.assignment_id, Role.SPECIALIST,
            specialist.manifest, {"claims": [{"claim_id": "H1", "text": "A valve leaked", "branch_id": "B1",
                                              "kind": "incident_event", "parent_claim_ids": ["H0"]}],
                                  "needs": [{"need_id": "N1", "target_ids": ["H1"],
                                             "slots": [{"slot_id": "s1", "description": "leak"}]}]}))
        wf.review_pending["H1"] = "test"
        wf._queue_reviews()
        self.assertEqual(reviews(wf), [])
        self.assertIn("H1", wf.review_pending)


class HypothesisRoom(unittest.TestCase):
    def test_room_counts_live_hypotheses_but_not_the_reported_incident(self):
        wf, specialist = setup_workflow()
        wf.max_open_hypotheses = 3
        self.assertEqual(wf.open_hypothesis_ids(), ())
        submit_specialist(wf, specialist, "SR-1", {"claims": [
            {"claim_id": f"H{i}", "text": f"Cause {i}", "branch_id": f"B{i}", "kind": "case_claim",
             "parent_claim_ids": ["H0"]} for i in (1, 2)]})
        self.assertEqual(wf.hypothesis_room(), 1)
        wf.claim_standing["H1"] = {"state": "withdrawn"}
        self.assertEqual(wf.hypothesis_room(), 2)

    def test_the_specialists_starting_the_case_share_the_room(self):
        wf, specialist = setup_workflow()
        self.assertEqual(wf.hypothesis_room(), 12)
        self.assertEqual(wf.hypothesis_room(specialist), 6)  # two Specialists start the case
        self.assertEqual(sahs_assignment_from_cferp(specialist, wf).hypothesis_room, 6)

    def test_the_limit_must_be_positive(self):
        with self.assertRaises(Exception):
            CFERPWorkflow("C", max_open_hypotheses=0)


class RefreshAtStart(unittest.TestCase):
    def test_a_queued_job_sees_documents_that_arrived_while_it_waited(self):
        wf, specialist = setup_workflow()
        old_manifest = specialist.manifest
        wf.register_material(event_id="MAT-E2", material=MaterialRecord(
            "DOC-2", "v1", "hash-2", "Late log", "log", content="The valve was replaced."))
        wf.start_assignment(specialist.assignment_id)
        refreshed = wf.assignments[specialist.assignment_id]
        self.assertEqual(refreshed.manifest, wf.lead.manifest())
        self.assertNotEqual(refreshed.manifest, old_manifest)
        self.assertIn("DOC-2", [m.material_id for m in refreshed.context["source_catalog"]])
        self.assertEqual(wf.lead.work[specialist.assignment_id].manifest, refreshed.manifest)
        self.assertTrue(any(e.kind == "assignment_refreshed" for e in wf.lead.events))


class ResendFirstJob(unittest.TestCase):
    def test_a_failed_first_specialist_job_is_sent_once_more_and_only_once(self):
        wf, specialist = setup_workflow()
        wf.start_assignment(specialist.assignment_id)
        wf.fail_assignment(specialist.assignment_id, "empty answer")
        resent = [a for a in wf.assignments.values() if a.context.get("resent_from") == specialist.assignment_id]
        self.assertEqual(len(resent), 1)
        wf.start_assignment(resent[0].assignment_id)
        wf.fail_assignment(resent[0].assignment_id, "empty again")
        self.assertFalse(any(a.context.get("resent_from") == resent[0].assignment_id
                             for a in wf.assignments.values()))


class LeadModelHelper(unittest.TestCase):
    def test_the_runtime_helper_asks_the_model_for_duplicates_and_profiles(self):
        from orchestration.v3_runtime import ModelLeadSemanticAssistant

        class Model:
            def __init__(self):
                self.tasks = []

            def ask(self, task, system, payload):
                self.tasks.append(task)
                return {"claims": [], "questions": []} if task == "cferp_find_duplicates" else {"profile_ids": ["m"]}

        model = Model()
        helper = ModelLeadSemanticAssistant(model)
        self.assertEqual(helper.find_duplicates({"new_claims": []}), {"claims": [], "questions": []})
        self.assertEqual(helper.pick_profiles({"profiles": []}), ["m"])
        self.assertEqual(model.tasks, ["cferp_find_duplicates", "cferp_pick_profiles"])



def fresh_case(**settings):
    """A workflow with the standing claim questions and explore rounds switched on."""
    wf = CFERPWorkflow("CASE-7", **settings)
    wf.register_material(event_id="MAT-E1", material=MaterialRecord(
        "DOC-1", "v1", "hash-1", "Hydraulic manual", "manual",
        content="A leaking valve can cause hydraulic pressure loss."))
    first, = wf.initialize_case(
        event_id="CASE-E1",
        case_packet={"reported_claims": [{"claim_id": "H0", "text": "Carrier beam fell", "kind": "case_claim"}]},
        specialist_profiles=({"profile_id": "other", "cues": [], "direction": "check alternatives"},))
    return wf, first


def hypothesis(cid, text="A valve leaked"):
    return {"claim_id": cid, "text": text, "branch_id": f"B-{cid}", "kind": "case_claim", "parent_claim_ids": ["H0"]}


def finish_everything(wf):
    """Retire every open job, as if each had run and found nothing."""
    for wid, item in tuple(wf.lead.work.items()):
        if item.state == JobState.QUEUED:
            wf.lead.transition_work(wid, JobState.SUPERSEDED, reason="test: nothing found")


class StandingQuestions(unittest.TestCase):
    def test_every_proposed_claim_gets_a_question_and_a_search(self):
        wf, first = fresh_case()
        submit_specialist(wf, first, "SR-1", {"claims": [hypothesis("H1"), hypothesis("H2", "The pump failed")]})
        for cid in ("H1", "H2"):
            need = wf.lead.needs[f"claim:{cid}"]
            self.assertEqual(need.target_ids, (cid,))
            self.assertIn(wf.claims[cid].text, need.slots[0].description)
            self.assertTrue(any(f"claim:{cid}" in a.need_ids for a in wf.assignments.values()
                                if a.role == Role.EVIDENCE_WORKER))

    def test_the_reported_incident_gets_no_question(self):
        wf, _ = fresh_case()
        self.assertNotIn("claim:H0", wf.lead.needs)

    def test_a_new_document_is_not_searched_for_a_closed_claim(self):
        wf, first = fresh_case()
        submit_specialist(wf, first, "SR-1", {"claims": [hypothesis("H1")]})
        wf.claim_standing["H1"] = {"state": "withdrawn"}
        wf._retire_work_for(["H1"], "withdrawn")  # as the Lead does when the decision is booked
        wf.register_material(event_id="MAT-E2", material=MaterialRecord(
            "DOC-2", "v1", "hash-2", "Late log", "log", content="The valve was replaced.",
            related_claim_ids=("H1",), provenance_complete=True))
        self.assertNotIn("need:material:DOC-2:H1", wf.lead.needs)


class ExploreRounds(unittest.TestCase):
    def quiet_case(self, **settings):
        wf, first = fresh_case(**settings)
        submit_specialist(wf, first, "SR-1", {"claims": [hypothesis("H1")]})
        wf.claim_standing["H1"] = {"state": "withdrawn", "reason": "the record shows no leak"}
        finish_everything(wf)
        wf._queue_available()
        return wf

    def explores(self, wf):
        return [a for a in wf.assignments.values() if a.owner_id == "lead-explore"]

    def test_a_quiet_case_with_room_asks_for_new_explanations_with_what_was_set_aside(self):
        wf = self.quiet_case()
        explore, = self.explores(wf)
        self.assertEqual(explore.context["mode"], "initial")
        self.assertEqual(explore.target_ids, ("H0",))
        row, = explore.context["lead_feedback"]
        self.assertEqual((row["claim_id"], row["state"], row["reason"]), ("H1", "withdrawn", "the record shows no leak"))
        typed = sahs_assignment_from_cferp(explore, wf)
        self.assertEqual(typed.initial_case_packet["reported_claims"][0]["claim_id"], "H0")
        self.assertEqual(typed.hypothesis_room, 12)

    def test_no_round_while_work_is_queued(self):
        wf, first = fresh_case()
        submit_specialist(wf, first, "SR-1", {"claims": [hypothesis("H1")]})
        self.assertEqual(self.explores(wf), [])

    def test_no_round_when_the_case_is_full(self):
        wf = self.quiet_case(max_open_hypotheses=1)
        self.assertEqual(len(self.explores(wf)), 1)  # H1 withdrawn, so there is room
        wf2, first = fresh_case(max_open_hypotheses=1)
        submit_specialist(wf2, first, "SR-1", {"claims": [hypothesis("H1")]})
        finish_everything(wf2)
        wf2._queue_available()
        self.assertEqual(self.explores(wf2), [])

    def test_at_most_three_rounds(self):
        wf = self.quiet_case()
        for _ in range(5):
            finish_everything(wf)
            wf._queue_available()
        self.assertEqual(len(self.explores(wf)), 3)
        self.assertTrue(any(e.kind == "explore_round_queued" for e in wf.lead.events))


if __name__ == "__main__":
    unittest.main()
