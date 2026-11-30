"""A revisit can keep, narrow, withdraw or add an alternative to its target claims;
the model decides, validation only checks IDs. Limits count what a proposal adds."""
from __future__ import annotations

from dataclasses import replace
import unittest

from sahs.config import SpecialistConfig
from sahs.engine import SpecialistEngine
from sahs.engine_contracts import CausalGraph, Proposition
from sahs.history import InMemoryRunHistoryStore
from sahs.prompt_builder import PROPOSAL_FORMAT_SCHEMA, SYSTEM_INSTRUCTIONS
from sahs.solver.clingo_solver import ClingoCandidateSolver
from sahs.validation import validate_proposal_batch
from tests.test_sahs_engine import ScriptedProposer, assignment, batch

ANNOTATION = {"annotation_id": "A1", "target_id": "beam-fell", "material_id": "m1",
              "exact_text": "The beam fell at 13:03.", "effect": "supports", "rationale": "It says so."}


def revisit(**updates):
    base = replace(assignment(mode="revision"), target_proposition_ids=("beam-fell",),
                   focal_proposition_id="beam-fell", assessor_annotations=(ANNOTATION,))
    return replace(base, **updates)


def revision(action="keep", pid="beam-fell", replacements=(), annotations=("A1",), reason="fits"):
    return {"proposition_id": pid, "action": action, "replacement_ids": list(replacements),
            "annotation_ids": list(annotations), "reason": reason}


def check(*rows, task=None):
    out = validate_proposal_batch(batch(revisions=list(rows)), task or revisit())
    return out.revisions, [r for r in out.rejected_fragments if r.fragment_type.startswith("revision")]


class Revisions(unittest.TestCase):
    def test_each_action_is_accepted_with_valid_ids(self):
        for action, replacements in (("keep", ()), ("withdraw", ()), ("narrow", ("valve-leaked",)),
                                     ("alternative", ("pressure-loss", "valve-leaked"))):
            kept, rejected = check(revision(action, replacements=replacements))
            self.assertEqual(rejected, [], action)
            self.assertEqual((kept[0].action, kept[0].replacement_ids), (action, replacements))

    def test_a_claim_outside_the_revisit_is_rejected(self):
        kept, rejected = check(revision(pid="valve-leaked"))
        self.assertEqual(kept, ())
        self.assertIn("claim this revisit is about", rejected[0].reason)

    def test_a_second_revision_for_the_same_claim_is_rejected(self):
        kept, rejected = check(revision("keep"), revision("withdraw"))
        self.assertEqual([r.action for r in kept], ["keep"])
        self.assertIn("more than one revision", rejected[0].reason)

    def test_narrow_and_alternative_must_name_new_propositions_of_this_reply(self):
        for replacements in ((), ("beam-fell",), ("not-proposed",)):
            kept, rejected = check(revision("narrow", replacements=replacements))
            self.assertEqual(kept, ())
            self.assertIn("proposed in this reply", rejected[0].reason)

    def test_keep_and_withdraw_take_no_replacements(self):
        kept, rejected = check(revision("withdraw", replacements=("valve-leaked",)))
        self.assertEqual(kept, ())
        self.assertIn("takes no replacement_ids", rejected[0].reason)

    def test_a_revision_must_cite_supplied_annotations(self):
        for annotations in ((), ("A9",)):
            kept, rejected = check(revision(annotations=annotations))
            self.assertEqual(kept, ())
            self.assertIn("assessor annotation IDs", rejected[0].reason)

    def test_an_unknown_action_is_rejected(self):
        kept, rejected = check(revision("promote"))
        self.assertEqual(kept, ())

    def test_outside_a_revisit_any_revision_is_rejected(self):
        kept, rejected = check(revision(), task=assignment())
        self.assertEqual(kept, ())
        self.assertTrue(rejected)

    def test_a_reply_without_revisions_is_still_valid(self):
        self.assertEqual(validate_proposal_batch(batch(), revisit()).revisions, ())


class EngineCarriesRevisions(unittest.TestCase):
    def engine(self, replies, config=None):
        return SpecialistEngine(ScriptedProposer(replies), ClingoCandidateSolver(), InMemoryRunHistoryStore(),
                                config or SpecialistConfig())

    def test_the_result_carries_the_revisit_decisions(self):
        output = self.engine([batch(revisions=[revision("narrow", replacements=("valve-leaked",))]),
                              batch(proposed_propositions=[], proposed_rules=[])]).run(revisit())
        self.assertEqual([(r.proposition_id, r.action) for r in output.claim_revisions], [("beam-fell", "narrow")])
        self.assertFalse(any("no revision given" in w for w in output.validation_warnings))

    def test_a_target_left_undecided_is_reported(self):
        output = self.engine([batch(), batch(proposed_propositions=[], proposed_rules=[])]).run(revisit())
        self.assertEqual(output.claim_revisions, ())
        self.assertIn("no revision given for: beam-fell", output.validation_warnings)


class ProposalLimits(unittest.TestCase):
    def big_graph(self, n):
        return CausalGraph(tuple(Proposition(f"p{i}", f"Claim {i}", "case_claim", "hypothetical")
                                 for i in range(n))
                           + (Proposition("beam-fell", "Carrier beam fell", "incident_event", "reported"),))

    def test_a_full_case_graph_does_not_block_a_small_proposal(self):
        task = replace(assignment(), relevant_graph=self.big_graph(60))
        engine = SpecialistEngine(ScriptedProposer([batch(), batch(proposed_propositions=[], proposed_rules=[])]),
                                  ClingoCandidateSolver(), InMemoryRunHistoryStore())
        output = engine.run(task)
        self.assertNotEqual(output.status, "invalid_proposal", output.diagnostics)

    def test_a_proposal_adding_too_many_propositions_is_refused(self):
        props = [{"proposition_id": f"n{i}", "text": f"New claim {i}", "kind": "case_claim",
                  "source_refs": [], "time_scope": None} for i in range(3)]
        too_big = batch(proposed_propositions=props, proposed_rules=[])
        engine = SpecialistEngine(ScriptedProposer([too_big, too_big]),
                                  ClingoCandidateSolver(), InMemoryRunHistoryStore(),
                                  SpecialistConfig(max_new_propositions=2))
        output = engine.run(assignment())
        self.assertEqual(output.status, "invalid_proposal")
        self.assertIn("adds 3 propositions; at most 2 per proposal", output.diagnostics[0])


class RevisionsReachTheRunFile(unittest.TestCase):
    def test_the_bridge_keeps_each_revision_with_its_job_and_status(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from cferp.contracts import Role
        from sahs.engine_contracts import ClaimRevision
        from tests.test_job_failure_containment import FakeWorkflow, make_bridge
        workflow = FakeWorkflow()
        workflow.add(Role.SPECIALIST, "S1")
        output = SimpleNamespace(status="invalid_proposal", diagnostics=("bad",), resource_usage={},
                                 claim_revisions=(ClaimRevision("H1", "withdraw", (), ("A1",), "contradicted"),))
        bridge = make_bridge(workflow, Role.SPECIALIST, output, max_job_failures=3)
        with patch("orchestration.v3_bridge.sahs_assignment_from_cferp", return_value=object()):
            bridge.execute("S1")
        self.assertEqual(bridge.specialist_revisions, [{
            "assignment_id": "S1", "status": "invalid_proposal", "proposition_id": "H1", "action": "withdraw",
            "replacement_ids": [], "annotation_ids": ["A1"], "reason": "contradicted"}])


class Wiring(unittest.TestCase):
    def test_the_schema_and_prompt_ask_for_revisions(self):
        self.assertIn("revisions", PROPOSAL_FORMAT_SCHEMA["required"])
        item = PROPOSAL_FORMAT_SCHEMA["properties"]["revisions"]["items"]
        self.assertEqual(item["properties"]["action"]["enum"], ["keep", "narrow", "withdraw", "alternative"])
        self.assertIn("When task.mode is revision", SYSTEM_INSTRUCTIONS)


if __name__ == "__main__":
    unittest.main()
