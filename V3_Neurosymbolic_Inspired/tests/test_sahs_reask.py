"""A refused Specialist reply is shown to the model with the reason and asked once
more; the limits are in the prompt; a revisit adds only claims its decisions name."""
from __future__ import annotations

from dataclasses import replace
import unittest

from sahs.config import SpecialistConfig
from sahs.engine import SpecialistEngine
from sahs.history import InMemoryRunHistoryStore
from sahs.prompt_builder import SYSTEM_INSTRUCTIONS
from sahs.solver.clingo_solver import ClingoCandidateSolver
from sahs.validation import validate_proposal_batch
from tests.test_sahs_engine import ScriptedProposer, assignment, batch
from tests.test_sahs_revisions import revision, revisit


def props(n, prefix="n"):
    return [{"proposition_id": f"{prefix}{i}", "text": f"New claim {i}", "kind": "case_claim",
             "source_refs": [], "time_scope": None} for i in range(n)]


class FailingProposer(ScriptedProposer):
    def propose(self, request):
        self.requests.append(request)
        self.calls_made += 1
        raise TimeoutError("timed out")


def engine(replies, config=None, proposer=None):
    proposer = proposer or ScriptedProposer(replies)
    return proposer, SpecialistEngine(proposer, ClingoCandidateSolver(), InMemoryRunHistoryStore(),
                                      config or SpecialistConfig())


class ReAsk(unittest.TestCase):
    def test_a_too_big_reply_is_asked_again_with_the_reason_and_the_corrected_reply_is_used(self):
        proposer, eng = engine([batch(proposed_propositions=props(13), proposed_rules=[]), batch(),
                                batch(proposed_propositions=[], proposed_rules=[])])
        output = eng.run(assignment())
        self.assertNotIn(output.status, {"invalid_proposal", "generation_failed"}, output.diagnostics)
        first, second = proposer.requests[:2]
        self.assertNotIn("previous_response_rejected", first.context)
        rejected = second.context["previous_response_rejected"]
        self.assertIn("adds 13 propositions; at most 12 per proposal", rejected["reason"])
        self.assertEqual(len(rejected["previous_reply"]["proposed_propositions"]), 13)
        self.assertEqual(output.resource_usage["refused_replies"],
                         ["proposal adds 13 propositions; at most 12 per proposal"])
        self.assertTrue(output.resource_usage["reply_accepted"])

    def test_a_reply_over_the_hard_cap_says_how_big_it_was(self):
        proposer, eng = engine([batch(proposed_propositions=props(66), proposed_rules=[]), batch(),
                                batch(proposed_propositions=[], proposed_rules=[])])
        eng.run(assignment())
        self.assertIn("at most 40; this reply has 66",
                      proposer.requests[1].context["previous_response_rejected"]["reason"])

    def test_two_refused_replies_fail_with_both_reasons(self):
        bad = {"schema_version": "1", "root_cause": "claimed"}
        too_big = batch(proposed_propositions=props(13), proposed_rules=[])
        proposer, eng = engine([too_big, bad])
        output = eng.run(assignment())
        self.assertEqual(output.status, "invalid_proposal")
        self.assertIn("refused on 2 replies", output.diagnostics[0])
        self.assertIn("adds 13 propositions", output.diagnostics[0])
        self.assertEqual(proposer.calls_made, 2)
        self.assertFalse(output.resource_usage["reply_accepted"])

    def test_a_good_first_reply_is_asked_once(self):
        proposer, eng = engine([batch(), batch(proposed_propositions=[], proposed_rules=[])])
        output = eng.run(assignment())
        self.assertNotIn("previous_response_rejected", proposer.requests[0].context)
        self.assertEqual(output.resource_usage["refused_replies"], [])

    def test_a_model_failure_is_not_asked_again(self):
        proposer, eng = engine([], proposer=FailingProposer([]))
        output = eng.run(assignment())
        self.assertEqual(output.status, "generation_failed")
        self.assertEqual(proposer.calls_made, 1)

    def test_retries_can_be_turned_off(self):
        proposer, eng = engine([batch(proposed_propositions=props(13), proposed_rules=[])],
                               SpecialistConfig(max_output_retries=0))
        output = eng.run(assignment())
        self.assertEqual(output.status, "invalid_proposal")
        self.assertEqual(proposer.calls_made, 1)


class CaseRoom(unittest.TestCase):
    """The Lead's room for new hypotheses reaches the model as a plain field, with no
    sentence about limits in the instructions (that wording made gpt-oss answer empty)."""

    def test_the_room_is_a_task_field_and_the_instructions_name_no_limit(self):
        proposer, eng = engine([batch(), batch(proposed_propositions=[], proposed_rules=[])])
        eng.run(replace(assignment(), hypothesis_room=3))
        self.assertEqual(proposer.requests[0].context["task"]["hypothesis_room"], 3)
        self.assertNotIn("limits", proposer.requests[0].context["task"])
        self.assertNotIn("task.limits", SYSTEM_INSTRUCTIONS)

    def test_without_a_case_limit_the_field_is_absent(self):
        proposer, eng = engine([batch(), batch(proposed_propositions=[], proposed_rules=[])])
        eng.run(assignment())
        self.assertNotIn("hypothesis_room", proposer.requests[0].context["task"])

    def test_a_reply_over_the_room_is_asked_again_saying_so(self):
        proposer, eng = engine([batch(), batch(proposed_propositions=props(1), proposed_rules=[]),
                                batch(proposed_propositions=[], proposed_rules=[])])
        output = eng.run(replace(assignment(), hypothesis_room=1))
        self.assertIn("adds 2 propositions; at most 1 per proposal (the case has room for 1 more hypotheses)",
                      output.resource_usage["refused_replies"][0])
        self.assertTrue(output.resource_usage["reply_accepted"])

    def test_a_narrow_on_a_full_case_still_fits(self):
        out_ok = engine([batch(proposed_propositions=props(1, "v"), proposed_rules=[],
                               revisions=[revision("narrow", replacements=("v0",))]),
                         batch(proposed_propositions=[], proposed_rules=[])])[1].run(
            replace(revisit(), hypothesis_room=0))
        self.assertEqual([r.action for r in out_ok.claim_revisions], ["narrow"])


class RevisitClaims(unittest.TestCase):
    def test_a_revisit_claim_not_named_by_a_decision_is_dropped_and_the_rest_kept(self):
        out = validate_proposal_batch(batch(revisions=[revision("narrow", replacements=("valve-leaked",))]),
                                      revisit())
        self.assertEqual([p.proposition_id for p in out.proposed_propositions], ["valve-leaked"])
        dropped = [f for f in out.rejected_fragments if f.fragment_type == "revisit_proposition"]
        self.assertEqual([f.fragment_id for f in dropped], ["pressure-loss"])
        self.assertEqual([r.action for r in out.revisions], ["narrow"])
        # a rule that needs the dropped claim goes with it
        self.assertNotIn("rule-leak-pressure", [r.rule_id for r in out.proposed_rules])

    def test_a_keep_adds_no_claims(self):
        out = validate_proposal_batch(batch(revisions=[revision("keep")]), revisit())
        self.assertEqual(out.proposed_propositions, ())
        self.assertEqual(out.revisions[0].action, "keep")

    def test_first_time_jobs_keep_all_their_claims(self):
        out = validate_proposal_batch(batch(), assignment())
        self.assertEqual(len(out.proposed_propositions), 2)

    def test_a_revisit_over_its_own_limit_is_asked_again(self):
        names = tuple(p["proposition_id"] for p in props(5))
        too_big = batch(proposed_propositions=props(5), proposed_rules=[],
                        revisions=[revision("alternative", replacements=names)])
        proposer, eng = engine([too_big, batch(revisions=[revision("keep")]),
                                batch(proposed_propositions=[], proposed_rules=[])])
        output = eng.run(revisit())
        self.assertIn("adds 5 propositions; at most 4 per revisit", output.resource_usage["refused_replies"][0])
        self.assertEqual([r.action for r in output.claim_revisions], ["keep"])

    def test_the_targeted_expansion_of_a_revisit_is_not_held_to_decisions(self):
        out = validate_proposal_batch(batch(), revisit(), revisit=False)
        self.assertEqual(len(out.proposed_propositions), 2)


class ReachesTheRunFile(unittest.TestCase):
    def test_the_bridge_keeps_reasks_and_dropped_claims(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from cferp.contracts import Role
        from sahs.engine_contracts import RejectedFragment
        from tests.test_job_failure_containment import FakeWorkflow, make_bridge
        workflow = FakeWorkflow()
        workflow.add(Role.SPECIALIST, "S1")
        output = SimpleNamespace(
            status="invalid_proposal", diagnostics=("bad",),
            resource_usage={"refused_replies": ["too many"], "reply_accepted": False},
            rejected_fragments=(RejectedFragment("revisit_proposition", "P9", "not named"),
                                RejectedFragment("rule", "R1", "unknown")))
        bridge = make_bridge(workflow, Role.SPECIALIST, output, max_job_failures=3)
        with patch("orchestration.v3_bridge.sahs_assignment_from_cferp", return_value=object()):
            bridge.execute("S1")
        self.assertEqual(bridge.specialist_reasks, [{"assignment_id": "S1", "status": "invalid_proposal",
                                                     "reasons": ["too many"], "recovered": False}])
        self.assertEqual(bridge.specialist_dropped_claims,
                         [{"assignment_id": "S1", "proposition_id": "P9", "reason": "not named"}])


if __name__ == "__main__":
    unittest.main()
