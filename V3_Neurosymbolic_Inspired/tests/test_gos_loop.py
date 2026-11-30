"""The Graph-of-States Lead loop: belief-state rules in code, the Specialist's three belief
tasks with bookkeeping checks, and the loop that ties them to the Lead's jobs."""
from __future__ import annotations

from types import SimpleNamespace
import unittest

from cferp.belief import BeliefState
from cferp.contracts import JobState, Role, SlotState
from cferp.workflow import AssessmentEffect, AssessmentRecord, CFERPWorkflow, MaterialRecord
from sahs.belief_calls import (BELIEF_TASK_SCHEMAS, BeliefOutputError, BeliefSpecialist, check_conclude,
                               check_start, check_update)


def cand(cid, conf, label=None):
    return {"id": cid, "label": label or f"cause {cid}", "confidence": conf, "why": "because"}


class Rules(unittest.TestCase):
    def state(self, **kw):
        s = BeliefState(**kw)
        s.add("A", "heart", 1, 0.6)
        s.add("B", "gut", 1, 0.3)
        return s

    def test_the_focus_is_the_top_open_hypothesis_and_ties_keep_the_order_added(self):
        s = self.state()
        self.assertEqual(s.focus().hypothesis_id, "A")
        s.set_confidence("B", 0.6)
        self.assertEqual(s.focus().hypothesis_id, "A")

    def test_drill_down_needs_the_gap_and_the_support(self):
        s = self.state(gap=0.3, min_support=2)
        self.assertTrue(s.drill_ready(2))
        self.assertFalse(s.drill_ready(1))
        s.set_confidence("B", 0.4)
        self.assertFalse(s.drill_ready(5))

    def test_backtrack_prunes_below_the_level_whose_ancestor_lost_the_lead(self):
        s = self.state()
        s.add("A1", "spasm", 2, 0.7, parent_id="A")
        s.add("A2", "clot", 2, 0.2, parent_id="A")
        s.level = 2
        self.assertIsNone(s.check_backtrack())
        s.set_confidence("A", 0.1)
        self.assertEqual(s.check_backtrack(), 1)
        self.assertEqual(s.level, 1)
        self.assertEqual({h.hypothesis_id for h in s.hypotheses.values() if h.status == "pruned"}, {"A1", "A2"})
        self.assertEqual(s.focus().hypothesis_id, "B")

    def test_an_empty_level_climbs_back_up(self):
        s = self.state()
        s.level = 2
        self.assertEqual(s.focus().hypothesis_id, "A")
        self.assertEqual(s.level, 1)

    def test_rounds_and_confidence_bounds(self):
        s = self.state(max_rounds=2)
        s.rounds = 2
        self.assertTrue(s.out_of_rounds())
        with self.assertRaises(ValueError):
            s.set_confidence("A", 1.5)


class Checks(unittest.TestCase):
    def test_start_takes_two_to_four_distinct_candidates(self):
        self.assertEqual(len(check_start({"candidates": [cand("A", .5), cand("B", .4)]}, {})["candidates"]), 2)
        for rows in ([cand("A", .5)], [cand(c, .1) for c in "ABCDE"], [cand("A", .5), cand("A", .4)],
                     [cand("A", 2), cand("B", .1)]):
            with self.assertRaises(BeliefOutputError):
                check_start({"candidates": rows}, {})

    def test_update_needs_a_confidence_for_every_open_hypothesis(self):
        payload = {"level": 2, "hypotheses": [{"id": "A", "level": 1, "status": "open"},
                                              {"id": "A1", "level": 2, "status": "open"},
                                              {"id": "B", "level": 1, "status": "pruned"}]}
        ok = {"edits": [{"id": "A", "confidence": .7, "why": "x"}, {"id": "A1", "confidence": .6, "why": "y"}],
              "new": []}
        self.assertEqual(len(check_update(ok, payload)["edits"]), 2)
        with self.assertRaisesRegex(BeliefOutputError, "missing: A1"):
            check_update({**ok, "edits": ok["edits"][:1]}, payload)
        with self.assertRaisesRegex(BeliefOutputError, "open hypothesis"):
            check_update({**ok, "edits": ok["edits"] + [{"id": "B", "confidence": .1, "why": "z"}]}, payload)
        with self.assertRaises(BeliefOutputError):
            check_update({**ok, "new": [cand("N1", .1), cand("N2", .1), cand("N3", .1)]}, payload)

    def test_conclude_cannot_refine_when_it_must_answer(self):
        refine = {"decision": "refine", "answer": "", "report": "", "candidates": [cand("X", .5), cand("Y", .4)]}
        self.assertEqual(check_conclude(refine, {"hypotheses": []})["decision"], "refine")
        with self.assertRaisesRegex(BeliefOutputError, "must_answer"):
            check_conclude(refine, {"hypotheses": [], "must_answer": True})
        answer = {"decision": "answer", "answer": "Vasospastic angina", "report": "ECG and angiography.",
                  "candidates": []}
        self.assertEqual(check_conclude(answer, {})["answer"], "Vasospastic angina")

    def test_every_task_has_a_reply_format(self):
        self.assertEqual(set(BELIEF_TASK_SCHEMAS), {"belief_start", "belief_plan", "belief_update", "belief_conclude",
                                                    "belief_revise"})


class Model:
    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def ask(self, task, system, payload):
        self.seen.append((task, payload))
        return self.replies.pop(0)


class ReAsk(unittest.TestCase):
    def test_a_refused_reply_is_shown_back_once_with_the_reason(self):
        model = Model([{"candidates": [cand("A", .5)]}, {"candidates": [cand("A", .5), cand("B", .3)]}])
        out = BeliefSpecialist(model).start({"case_packet": {}})
        self.assertEqual(len(out["candidates"]), 2)
        self.assertIn("give 2 to 4 candidates", model.seen[1][1]["previous_response_rejected"]["reason"])

    def test_two_refused_replies_raise(self):
        model = Model([{"candidates": []}, {"candidates": []}])
        with self.assertRaisesRegex(BeliefOutputError, "refused on 2 replies"):
            BeliefSpecialist(model).start({})


def gos_case(**settings):
    wf = CFERPWorkflow("CASE-G", lead_loop="gos", belief_settings=settings)
    wf.register_material(event_id="M1", material=MaterialRecord(
        "DOC-1", "v1", "h1", "Presentation", "record", content="Chest pain after drinking; ECG showed ST elevation."))
    wf.register_material(event_id="M2", material=MaterialRecord(
        "DOC-2", "v1", "h2", "Angiography", "record", content="Coronary spasm was provoked."))
    start, = wf.initialize_case(
        event_id="CASE", case_packet={"incident_summary": "chest pain", "reported_claims": [
            {"claim_id": "H0", "text": "Chest pain and syncope after drinking", "kind": "incident_event"}]},
        specialist_profiles=({"profile_id": "other", "cues": [], "direction": "x"},))
    return wf, start


def run_job(wf, output):
    aid = wf.gos.pending_job
    wf.start_assignment(aid)
    wf.gos.submit(aid, output)
    return aid


def drain_searches(wf):
    """As if every queued search ran over the current documents and found nothing."""
    for need in wf.lead.needs.values():
        wf.need_last_search[need.need_id] = (wf.lead.manifest().material_index_version, need.version)
    for wid, item in tuple(wf.lead.work.items()):
        if item.role != Role.SPECIALIST and item.state == JobState.QUEUED:
            wf.lead.transition_work(wid, JobState.SUPERSEDED, reason="test: found nothing")
    wf._queue_available()


def support(wf, claim_id, material_id):
    wf.assessments[f"a-{claim_id}-{material_id}"] = AssessmentRecord(
        f"a-{claim_id}-{material_id}", claim_id, material_id, "v1", "p", "text", AssessmentEffect.SUPPORTS,
        "it says so", "x", wf.lead.manifest())


START = {"candidates": [cand("HEART", .6, "a heart cause"), cand("GUT", .3, "a gut cause")]}
NO_TESTS = {"tests": []}


def start_round(wf):
    """Run the start job, then the first round's (empty) test plan."""
    run_job(wf, START)
    run_job(wf, NO_TESTS)


class Loop(unittest.TestCase):
    def test_the_case_starts_with_one_belief_job_and_no_profile_specialists(self):
        wf, start = gos_case()
        self.assertEqual(start.context["mode"], "belief_start")
        self.assertEqual([a for a in wf.assignments.values() if a.role == Role.SPECIALIST], [start])
        self.assertIn("Chest pain", wf.gos.payload(start)["case_documents"][0]["text"])

    def test_start_puts_hypotheses_on_the_board_and_searches_for_the_focus_only(self):
        wf, _ = gos_case()
        start_round(wf)
        self.assertEqual(wf.claims["HEART"].text, "a heart cause")
        self.assertEqual(wf.gos.round_focus, "HEART")
        searches = [a for a in wf.assignments.values() if a.role == Role.EVIDENCE_WORKER]
        self.assertTrue(searches)
        self.assertTrue(all(a.target_ids == ("HEART",) for a in searches))

    def test_no_update_until_the_round_settles_then_one_update(self):
        wf, _ = gos_case()
        start_round(wf)
        self.assertEqual(wf.gos.phase, "evidence")
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "update")
        self.assertEqual(wf.assignments[wf.gos.pending_job].context["mode"], "belief_update")

    def test_a_clear_lead_with_support_asks_to_conclude_and_refine_goes_one_level_down(self):
        wf, _ = gos_case(min_support=2)
        start_round(wf)
        drain_searches(wf)
        support(wf, "HEART", "DOC-1")
        support(wf, "HEART", "DOC-2")
        run_job(wf, {"edits": [{"id": "HEART", "confidence": .8, "why": "ECG"},
                               {"id": "GUT", "confidence": .1, "why": "nothing"}], "new": []})
        self.assertEqual(wf.gos.phase, "conclude")
        conclude = wf.assignments[wf.gos.pending_job]
        self.assertFalse(conclude.context["must_answer"])
        run_job(wf, {"decision": "refine", "answer": "", "report": "",
                     "candidates": [cand("SPASM", .7, "coronary spasm"), cand("CLOT", .2, "coronary clot")]})
        run_job(wf, NO_TESTS)
        self.assertEqual(wf.gos.state.level, 2)
        self.assertEqual(wf.gos.round_focus, "SPASM")
        self.assertEqual(wf.claims["SPASM"].parent_claim_ids, ("HEART",))

    def test_without_enough_support_another_round_starts(self):
        wf, _ = gos_case(min_support=2)
        start_round(wf)
        drain_searches(wf)
        run_job(wf, {"edits": [{"id": "HEART", "confidence": .8, "why": "x"},
                               {"id": "GUT", "confidence": .1, "why": "y"}], "new": []})
        self.assertEqual(wf.gos.phase, "evidence")
        self.assertEqual(wf.gos.round_need, "focus:HEART:r2")
        old = wf.lead.needs["focus:HEART:r1"]
        self.assertTrue(all(s.state == SlotState.SUPERSEDED for s in old.slots))

    def test_backtracking_closes_the_pruned_hypotheses_on_the_board(self):
        wf, _ = gos_case(min_support=0)
        start_round(wf)
        drain_searches(wf)
        run_job(wf, {"edits": [{"id": "HEART", "confidence": .8, "why": "x"},
                               {"id": "GUT", "confidence": .1, "why": "y"}], "new": []})
        run_job(wf, {"decision": "refine", "answer": "", "report": "",
                     "candidates": [cand("SPASM", .7), cand("CLOT", .2)]})
        run_job(wf, NO_TESTS)
        drain_searches(wf)
        run_job(wf, {"edits": [{"id": "HEART", "confidence": .1, "why": "angiography normal"},
                               {"id": "GUT", "confidence": .5, "why": "pancreas"},
                               {"id": "SPASM", "confidence": .2, "why": "x"},
                               {"id": "CLOT", "confidence": .1, "why": "y"}], "new": []})
        self.assertEqual(wf.gos.state.level, 1)
        self.assertEqual(wf.claim_standing["SPASM"]["state"], "withdrawn")
        self.assertFalse(wf.claim_is_live("CLOT"))
        self.assertTrue(any(h["event"] == "updated" and h["backtracked_to"] == 1 for h in wf.gos.history))

    def test_the_last_round_must_answer_and_the_answer_ends_the_case(self):
        wf, _ = gos_case(max_rounds=1)
        start_round(wf)
        drain_searches(wf)
        run_job(wf, {"edits": [{"id": "HEART", "confidence": .5, "why": "x"},
                               {"id": "GUT", "confidence": .4, "why": "y"}], "new": []})
        conclude = wf.assignments[wf.gos.pending_job]
        self.assertTrue(conclude.context["must_answer"])
        self.assertTrue(wf.gos.payload(conclude)["must_answer"])
        run_job(wf, {"decision": "answer", "answer": "Coronary vasospasm", "report": "ECG", "candidates": []})
        self.assertEqual(wf.gos.phase, "done")
        self.assertEqual(wf.gos.prediction["answer"], "Coronary vasospasm")
        self.assertTrue(wf.gos.prediction["forced"])
        self.assertFalse(any(a.role == Role.EVIDENCE_WORKER and wf.lead.work[a.assignment_id].state == JobState.QUEUED
                             for a in wf.assignments.values()))

    def test_a_failed_conclude_falls_back_to_the_focus_after_one_more_try(self):
        wf, _ = gos_case(max_rounds=1)
        start_round(wf)
        drain_searches(wf)
        run_job(wf, {"edits": [{"id": "HEART", "confidence": .5, "why": "x"},
                               {"id": "GUT", "confidence": .4, "why": "y"}], "new": []})
        for _ in range(2):
            aid = wf.gos.pending_job
            wf.start_assignment(aid)
            wf.fail_assignment(aid, "empty answer")
        self.assertEqual(wf.gos.prediction["by"], "fallback")
        self.assertEqual(wf.gos.prediction["answer"], "a heart cause")

    def test_a_round_waiting_on_an_outside_reply_is_closed_only_when_nothing_else_can_happen(self):
        wf, _ = gos_case()
        start_round(wf)
        search = next(wid for wid, item in wf.lead.work.items() if item.role == Role.EVIDENCE_WORKER)
        wf.start_assignment(search)
        wf.lead.finish_work(search, state=JobState.WAITING_EXTERNAL)
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "evidence")
        self.assertTrue(wf.gos.release_stuck())
        self.assertEqual(wf.gos.phase, "update")


class PlannedTests(unittest.TestCase):
    TESTS = {"tests": [{"request": "ECG recorded during an episode", "why": "spasm shows as ST change"},
                       {"request": "Coronary angiography", "why": "rules out fixed narrowing"}]}

    def planned_case(self):
        wf, _ = gos_case()
        run_job(wf, START)
        plan = wf.assignments[wf.gos.pending_job]
        self.assertEqual(plan.context["mode"], "belief_plan")
        self.assertEqual(wf.gos.payload(plan)["tests_already_requested"], [])
        run_job(wf, self.TESTS)
        return wf

    def test_each_planned_test_becomes_a_reviewed_request_on_the_rounds_question(self):
        wf = self.planned_case()
        tests = [r for rid, r in wf.lead.requests.items() if rid.startswith("test:")]
        self.assertEqual([r.wording for r in tests], ["ECG recorded during an episode", "Coronary angiography"])
        self.assertTrue(all(r.origin_ids == (wf.gos.round_need,) and r.target_ids == ("HEART",) for r in tests))
        reviews = [a for a in wf.assignments.values() if a.context.get("task_kind") == "request_review"]
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[0].context["why_it_may_help"], "spasm shows as ST change")

    def test_the_round_waits_for_its_requests_until_a_reply_is_recorded(self):
        wf = self.planned_case()
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "evidence")  # requests still under review
        for rid in [rid for rid in wf.lead.requests if rid.startswith("test:")]:
            wf.request_responses[rid] = ["DOC-2"]
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "update")

    def test_a_request_sent_with_no_reply_holds_the_round_until_nothing_else_can_happen(self):
        from dataclasses import replace as dc_replace
        from cferp.contracts import RequestDisposition
        wf = self.planned_case()
        for rid in [rid for rid in wf.lead.requests if rid.startswith("test:")]:
            wf.lead._requests[rid] = dc_replace(wf.lead.requests[rid], state=RequestDisposition.WAITING_RESPONSE)
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "evidence")
        self.assertTrue(wf.gos.release_stuck())

    def test_the_next_plan_sees_what_was_asked_and_a_repeat_is_refused(self):
        from sahs.belief_calls import check_plan
        wf = self.planned_case()
        asked = wf.gos._tests_so_far()
        self.assertEqual(asked[0]["request"], "ECG recorded during an episode")
        with self.assertRaisesRegex(BeliefOutputError, "already requested"):
            check_plan({"tests": [{"request": "ecg recorded during an episode", "why": "x"}]},
                       {"tests_already_requested": asked})
        with self.assertRaises(BeliefOutputError):
            check_plan({"tests": [{"request": f"t{i}", "why": "x"} for i in range(4)]}, {})

    def test_the_update_shows_each_reply_word_for_word(self):
        wf = self.planned_case()
        ecg = next(rid for rid in wf.lead.requests if rid.startswith("test:"))
        wf.request_responses[ecg] = ["DOC-2"]
        update = wf._assignment(role=Role.SPECIALIST, owner_id="x", purpose="x", context={"mode": "belief_update"})
        results = wf.gos.payload(update)["test_results"]
        self.assertEqual(results[0]["request"], "ECG recorded during an episode")
        self.assertEqual(results[0]["replies"], [{"document": "Angiography", "text": "Coronary spasm was provoked.",
                                                  "trimmed": False}])
        self.assertEqual(results[1]["replies"], [])

    def test_reply_text_is_trimmed_to_the_budget_newest_first(self):
        wf = self.planned_case()
        wf.gos.REPLY_CHARS, wf.gos.ALL_REPLY_CHARS = 10, 15
        for rid in [rid for rid in wf.lead.requests if rid.startswith("test:")]:
            wf.request_responses[rid] = ["DOC-1"]
        rows = wf.gos._tests_so_far()
        self.assertEqual([len(r["replies"][0]["text"]) for r in rows], [5, 10])
        self.assertTrue(all(r["replies"][0]["trimmed"] for r in rows))

    def test_documents_that_were_not_test_replies_are_shown_too(self):
        wf = self.planned_case()
        ecg = next(rid for rid in wf.lead.requests if rid.startswith("test:"))
        wf.request_responses[ecg] = ["DOC-2"]
        wf.register_material(event_id="M3", material=MaterialRecord(
            "DOC-3", "v1", "h3", "Late lab", "record", content="Hypophosphatemia and hypouricemia."))
        others = wf.gos._other_documents()
        self.assertEqual([d["document"] for d in others], ["Late lab", "Presentation"])
        self.assertEqual(others[0]["text"], "Hypophosphatemia and hypouricemia.")
        update = wf._assignment(role=Role.SPECIALIST, owner_id="x", purpose="x", context={"mode": "belief_update"})
        self.assertEqual(wf.gos.payload(update)["other_documents"], others)

    def test_a_failed_plan_lets_the_round_go_on_without_tests(self):
        wf, _ = gos_case()
        run_job(wf, START)
        for _ in range(2):
            aid = wf.gos.pending_job
            wf.start_assignment(aid)
            wf.fail_assignment(aid, "empty")
        self.assertIsNone(wf.gos.pending_job)
        self.assertTrue(any(h["event"] == "no_tests_planned" for h in wf.gos.history))
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "update")


class Wiring(unittest.TestCase):
    def test_the_update_instructions_point_to_the_test_results(self):
        from sahs.belief_calls import PLAN_SYSTEM, UPDATE_SYSTEM
        for system in (UPDATE_SYSTEM, PLAN_SYSTEM):
            self.assertIn("test_results", system)
            self.assertIn("other_documents", system)

    def test_the_request_review_knows_requests_go_to_the_cases_record_holder(self):
        from hera1.prompts import REVIEW_REQUEST
        self.assertIn("case's own record holder", REVIEW_REQUEST)

    def test_in_the_gos_loop_the_evidence_worker_drafts_no_requests_of_its_own(self):
        import sys
        from orchestration.v3_runtime import V3CaseRuntime
        from tests.test_prompt_guard_and_folding import LEGACY_ROOT
        sys.path.insert(0, str(LEGACY_ROOT))
        try:
            gos = V3CaseRuntime.from_ollama("c", model="m", lead_loop="gos")
            v05 = V3CaseRuntime.from_ollama("c", model="m")
        finally:
            sys.path.remove(str(LEGACY_ROOT))
        self.assertEqual(gos.bridge.evidence_worker_engine.config.max_request_calls, 0)
        self.assertEqual(v05.bridge.evidence_worker_engine.config.max_request_calls, 1)
        self.assertEqual(gos.workflow.lead_loop, "gos")


class Bridge(unittest.TestCase):
    def test_the_bridge_runs_belief_jobs_and_counts_a_refusal_as_a_job_failure(self):
        from orchestration.v3_bridge import V3PackageBridge
        wf, start = gos_case()
        bridge = V3PackageBridge(wf, specialist_engine=None, evidence_worker_engine=None,
                                 assessor_engine=None, max_job_failures=5)
        bridge.belief_specialist = BeliefSpecialist(Model([{"candidates": []}, {"candidates": []},
                                                           {"candidates": []}, {"candidates": []}]))
        bridge.execute(start.assignment_id)
        self.assertEqual(bridge.job_failures[0]["status"], "belief_failed")
        resent = wf.gos.pending_job
        self.assertNotEqual(resent, start.assignment_id)
        bridge.belief_specialist = BeliefSpecialist(Model([START]))
        bridge.execute(resent)
        self.assertEqual(wf.gos.round_focus, "HEART")


if __name__ == "__main__":
    unittest.main()


class Revisions(unittest.TestCase):
    """The Assessor sends a test request back: the Specialist rewrites it once or drops it."""
    TESTS = {"tests": [{"request": "Bronchoscopy with lavage", "why": "finds organisms sputum missed"}]}

    def revised_case(self, feedback="say why lavage is needed", suggested=""):
        from cferp.workflow import RoleResult
        wf, _ = gos_case()
        run_job(wf, START)
        run_job(wf, self.TESTS)
        rid = next(rid for rid in wf.lead.requests if rid.startswith("test:"))
        review = next(a for a in wf.assignments.values() if a.context.get("task_kind") == "request_review")
        wf.start_assignment(review.assignment_id)
        wf.submit_assessor_result(RoleResult("AR-1", review.assignment_id, Role.ASSESSOR, review.manifest,
            {"task_kind": "request_review", "request_id": rid, "disposition": "revise",
             "feedback": feedback, "revised_request": suggested}))
        return wf, rid

    def revise_job(self, wf):
        return next(iter(wf.gos.revise_jobs))

    def answer_revise(self, wf, output):
        job = self.revise_job(wf)
        wf.start_assignment(job)
        wf.gos.submit(job, output)

    def test_a_revise_queues_a_specialist_rewrite_that_sees_the_feedback(self):
        wf, rid = self.revised_case(suggested="Bronchoscopy with lavage, since sputum was poor")
        job = wf.assignments[self.revise_job(wf)]
        self.assertEqual(job.context["mode"], "belief_revise")
        self.assertIsNone(wf.gos.pending_job)
        payload = wf.gos.payload(job)
        self.assertEqual(payload["request"], "Bronchoscopy with lavage")
        self.assertEqual(payload["why"], "finds organisms sputum missed")
        self.assertEqual(payload["assessor_feedback"], "say why lavage is needed")
        self.assertEqual(payload["assessor_suggested_wording"], "Bronchoscopy with lavage, since sputum was poor")
        self.assertIn("test_results", payload)

    def test_the_round_waits_for_the_rewrite(self):
        wf, rid = self.revised_case()
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "evidence")
        self.assertFalse(wf.gos.release_stuck())

    def test_a_rewrite_replaces_the_request_and_goes_back_for_review(self):
        wf, rid = self.revised_case()
        self.answer_revise(wf, {"decision": "revise", "request": "Bronchoscopy with lavage: sputum was poor",
                                "why": "sputum samples were unusable"})
        self.assertEqual(wf.lead.requests[rid].state.value, "superseded")
        new = wf.lead.requests[rid + ":v2"]
        self.assertEqual((new.state.value, new.wording), ("assessor_review", "Bronchoscopy with lavage: sputum was poor"))
        reviews = [a for a in wf.assignments.values() if a.context.get("task_kind") == "request_review"
                   and a.context["request"].request_id == new.request_id]
        self.assertEqual(reviews[0].context["why_it_may_help"], "sputum samples were unusable")
        self.assertEqual(wf.gos.revise_jobs, {})

    def test_a_second_revise_closes_the_rewrite_as_rejected_and_the_round_goes_on(self):
        from cferp.workflow import RoleResult
        wf, rid = self.revised_case()
        self.answer_revise(wf, {"decision": "revise", "request": "Bronchoscopy, sputum poor", "why": "x"})
        review = next(a for a in wf.assignments.values() if a.context.get("task_kind") == "request_review"
                      and a.context["request"].request_id == rid + ":v2")
        wf.start_assignment(review.assignment_id)
        wf.submit_assessor_result(RoleResult("AR-2", review.assignment_id, Role.ASSESSOR, review.manifest,
            {"task_kind": "request_review", "request_id": rid + ":v2", "disposition": "revise",
             "feedback": "still vague", "revised_request": ""}))
        self.assertEqual(wf.lead.requests[rid + ":v2"].state.value, "rejected")
        self.assertEqual(wf.gos.revise_jobs, {})
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "update")

    def test_the_specialist_may_drop_the_request(self):
        wf, rid = self.revised_case()
        self.answer_revise(wf, {"decision": "drop", "request": "", "why": ""})
        self.assertEqual(wf.lead.requests[rid].state.value, "rejected")
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "update")

    def test_a_failed_rewrite_closes_the_request_without_a_retry(self):
        wf, rid = self.revised_case()
        job = self.revise_job(wf)
        wf.start_assignment(job)
        wf.fail_assignment(job, "model gave no answer")
        self.assertEqual(wf.lead.requests[rid].state.value, "rejected")
        self.assertEqual(wf.gos.revise_jobs, {})
        self.assertFalse(any(a.context.get("mode") == "belief_revise" and wf.lead.work[a.assignment_id].state
                             == JobState.QUEUED for a in wf.assignments.values()))
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "update")

    def test_a_request_left_in_revision_with_no_rewrite_does_not_hold_the_round(self):
        from dataclasses import replace as dc_replace
        from cferp.contracts import RequestDisposition
        wf, _ = gos_case()
        run_job(wf, START)
        run_job(wf, self.TESTS)
        rid = next(rid for rid in wf.lead.requests if rid.startswith("test:"))
        wf.lead._requests[rid] = dc_replace(wf.lead.requests[rid], state=RequestDisposition.REVISION)
        for wid, item in tuple(wf.lead.work.items()):
            if item.role == Role.ASSESSOR and item.state == JobState.QUEUED:
                wf.lead.transition_work(wid, JobState.SUPERSEDED, reason="test")
        drain_searches(wf)
        self.assertEqual(wf.gos.phase, "update")

    def test_the_revise_check(self):
        from sahs.belief_calls import check_revise
        payload = {"request": "Bronchoscopy with lavage"}
        self.assertEqual(check_revise({"decision": "drop", "request": "x", "why": "y"}, payload)["request"], "")
        self.assertEqual(check_revise({"decision": "revise", "request": "BAL: sputum poor", "why": "y"},
                                      payload)["request"], "BAL: sputum poor")
        for bad in ({"decision": "revise", "request": "bronchoscopy with lavage", "why": "y"},
                    {"decision": "revise", "request": "", "why": "y"},
                    {"decision": "maybe", "request": "a", "why": "y"}):
            with self.assertRaises(BeliefOutputError):
                check_revise(bad, payload)
