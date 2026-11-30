"""Assessor changes for v0.5 Step 1: packet IDs from the quote, consistent_with, and absence of a record."""
from __future__ import annotations

import unittest

from hera1 import EvidenceMaterial, Hera1Engine

from test_hera1 import FixedVersions, ScriptedModel, evidence_task, finding


def one_part(text, claim_type="other"):
    return {"hypothesis_id": "h1", "parts": [{"part_id": "p1", "claim_type": claim_type, "text": text}]}


def statement(quote, *, material_id="L1", source_id="D1", version="v1", rep="R1",
              kind="incident_observation", modality="asserted"):
    return {"statement_id": "s1", "material_id": material_id, "source_id": source_id,
            "source_version": version, "representation_id": rep, "quote": quote, "start_offset": 0,
            "kind": kind, "modality": modality, "scope": "incident", "timing": "incident"}


def run(text, claim, relation, *, row=None, materials=None, claim_type="other", versions=None,
        modality="asserted", about_records=False):
    materials = materials or (EvidenceMaterial("L1", "D1", "v1", "R1", text),)
    task = evidence_task(materials=materials, hypothesis=one_part(claim, claim_type))
    compared = {"parts": [{"part_id": "p1", "about_what_was_recorded": about_records,
                           "findings": [finding(relation, ["s1"], "reason")]}]}
    if relation == "consistent_with":
        compared["parts"][0]["findings"][0]["inference_bridge"] = "it fits"
    model = ScriptedModel([{"statements": [row or statement(text, modality=modality)]}, compared])
    return Hera1Engine(model, FixedVersions(versions=versions)).run(task)


class PacketIds(unittest.TestCase):
    TEXT = "The keeper plate remained bolted to the recovered link arm."

    def test_miscopied_ids_are_taken_from_the_packet_when_the_quote_is_found(self):
        row = statement(self.TEXT, source_id="D1x", version="v1-typo", rep="R9")
        result = run(self.TEXT, "The keeper plate stayed bolted.", "supports", row=row)
        out = result.payload["source_statements"][0]
        self.assertEqual((out["source_id"], out["source_version"], out["representation_id"]), ("D1", "v1", "R1"))
        self.assertTrue(out["ids_filled_from_packet"])
        self.assertEqual(result.payload["parts"][0]["relation"], "supports")

    def test_correct_ids_are_left_unmarked(self):
        result = run(self.TEXT, "The keeper plate stayed bolted.", "supports")
        self.assertNotIn("ids_filled_from_packet", result.payload["source_statements"][0])

    def test_a_quote_found_in_two_packet_materials_cannot_be_resolved(self):
        mats = (EvidenceMaterial("L1", "D1", "v1", "R1", self.TEXT), EvidenceMaterial("L2", "D2", "v1", "R2", self.TEXT))
        row = statement(self.TEXT, material_id="L?", source_id="D?")
        result = run(self.TEXT, "The keeper plate stayed bolted.", "supports", row=row, materials=mats,
                     versions={"D1": "v1", "D2": "v1"})
        self.assertEqual(result.status, "assessment_failed")


class ConsistentWith(unittest.TestCase):
    def test_consistent_with_is_kept_and_summarised(self):
        text = "The upper carrier edge contacts the housing in this view."
        result = run(text, "The carrier was wedged against the housing.", "consistent_with")
        self.assertEqual(result.payload["parts"][0]["relation"], "consistent_with")
        self.assertEqual(result.payload["evidence_effect"], "consistent")


class AbsenceOfRecord(unittest.TestCase):
    """The model labels the statement (not_recorded, negated, ...) and says whether the
    part is about what was recorded; code applies the rule to those two labels only."""

    def test_a_record_of_nothing_seen_does_not_support_that_something_happened(self):
        text = "No branch hydraulic pressure is visible."
        result = run(text, "There was a drop in hydraulic pressure in the lifting yokes.", "supports",
                     modality="not_recorded")
        self.assertEqual(result.payload["parts"][0]["relation"], "insufficient_or_unclear")
        self.assertEqual(result.payload["scope_guard_flags"][0]["rule"], "absence_of_record_does_not_settle_the_claim")

    def test_nor_contradict_it(self):
        text = "This sheet does not record the pressure on the isolated cylinder side of that valve."
        result = run(text, "The valve held pressure on the cylinder side.", "contradicts", modality="not_recorded")
        self.assertEqual(result.payload["parts"][0]["relation"], "insufficient_or_unclear")

    def test_it_can_support_a_part_the_model_says_is_about_what_was_recorded(self):
        text = "No sensor channel measuring flow through the valve was configured in the exported set."
        result = run(text, "Flow through the valve was not measured during the event.", "supports",
                     modality="not_recorded", about_records=True)
        self.assertEqual(result.payload["parts"][0]["relation"], "supports")
        self.assertEqual(result.payload["scope_guard_flags"], [])

    def test_the_models_label_is_never_rewritten_from_words_in_the_quote(self):
        for text, modality in (("No gross fracture or missing portion of that plate was recorded.", "asserted"),
                               ("I did not install a pin, block, or crib during my preparation.", "negated"),
                               ("Without any change in the reading.", "not_recorded")):
            result = run(text, "A claim.", "insufficient_or_unclear", modality=modality)
            self.assertEqual(result.payload["source_statements"][0]["modality"], modality)

    def test_a_negated_finding_can_support_a_negative_claim(self):
        text = "I did not install a pin, block, or crib during my preparation."
        result = run(text, "No restraint pin was installed.", "supports", modality="negated")
        self.assertEqual(result.payload["parts"][0]["relation"], "supports")


class AboutWhatWasRecorded(unittest.TestCase):
    def test_the_field_is_required_on_every_part(self):
        materials = (EvidenceMaterial("L1", "D1", "v1", "R1", "Some text."),)
        task = evidence_task(materials=materials, hypothesis=one_part("A claim."))
        compared = {"parts": [{"part_id": "p1", "findings": [finding("does_not_address", ["s1"], "r")]}]}
        model = ScriptedModel([{"statements": [statement("Some text.")]}, compared])
        result = Hera1Engine(model, FixedVersions()).run(task)
        self.assertEqual(result.status, "assessment_failed")

    def test_the_schema_requires_it(self):
        from hera1.schemas import COMPARE_STATEMENTS_SCHEMA
        part = COMPARE_STATEMENTS_SCHEMA["properties"]["parts"]["items"]
        self.assertIn("about_what_was_recorded", part["required"])
        self.assertEqual(part["properties"]["about_what_was_recorded"], {"type": "boolean"})


class QuoteLookup(unittest.TestCase):
    """A quote is located even when the model typed look-alike characters; the source's own
    characters are what is kept."""
    SOURCE = 'Flow through IV-RB3-17 was "not configured"\u00a0in the rolls-out set.'

    def statement_for(self, quote, offset=0):
        row = statement(self.SOURCE)
        return {**row, "quote": quote, "start_offset": offset}

    def test_look_alike_hyphens_quotes_and_spaces_are_located_and_the_source_text_is_kept(self):
        typed = 'Flow through IV\u2011RB3\u201117 was \u201cnot configured\u201d in the rolls\u2010out set.'
        result = run(self.SOURCE, "A claim.", "does_not_address", row=self.statement_for(typed))
        out = result.payload["source_statements"][0]
        self.assertEqual(result.status, "completed")
        self.assertEqual(out["quote"], self.SOURCE)
        self.assertTrue(out["quote_characters_folded"])

    def test_a_wrong_offset_is_corrected_when_the_folded_quote_occurs_once(self):
        typed = "IV\u2011RB3\u201117"
        result = run(self.SOURCE, "A claim.", "does_not_address", row=self.statement_for(typed, offset=40))
        out = result.payload["source_statements"][0]
        self.assertEqual(out["quote"], "IV-RB3-17")
        self.assertEqual(out["start_offset"], self.SOURCE.index("IV-RB3-17"))

    def test_an_exact_quote_is_not_marked(self):
        result = run(self.SOURCE, "A claim.", "does_not_address", row=self.statement_for(self.SOURCE))
        self.assertNotIn("quote_characters_folded", result.payload["source_statements"][0])

    def test_a_quote_that_is_not_there_says_not_found(self):
        result = run(self.SOURCE, "A claim.", "does_not_address",
                     row=self.statement_for("Flow through the valve was measured."))
        self.assertEqual(result.status, "assessment_failed")
        self.assertIn("quote not found in the supplied passage", result.diagnostics[0])

    def test_a_repeated_quote_with_a_wrong_offset_says_how_many_times_it_occurs(self):
        text = "Valve shut. Valve shut."
        result = run(text, "A claim.", "does_not_address",
                     row={**statement(text), "quote": "Valve shut.", "start_offset": 3})
        self.assertEqual(result.status, "assessment_failed")
        self.assertIn("occurs 2 times", result.diagnostics[0])

    def test_miscopied_ids_are_resolved_by_the_folded_quote(self):
        typed = "IV\u2011RB3\u201117"
        row = {**self.statement_for(typed), "material_id": "L?", "source_id": "D?"}
        result = run(self.SOURCE, "A claim.", "does_not_address", row=row)
        out = result.payload["source_statements"][0]
        self.assertEqual((out["material_id"], out["quote"]), ("L1", "IV-RB3-17"))


class OverridesReachTheRunFile(unittest.TestCase):
    def test_the_bridge_keeps_each_override_with_the_models_relation(self):
        from types import SimpleNamespace
        from orchestration.v3_bridge import V3PackageBridge
        result = run("No branch hydraulic pressure is visible.", "Pressure dropped.", "supports",
                     modality="not_recorded")
        bridge = V3PackageBridge(None, specialist_engine=None, evidence_worker_engine=None, assessor_engine=None)
        bridge._record_overrides("job-1", SimpleNamespace(payload=result.payload))
        self.assertEqual(bridge.assessor_overrides, [{
            "assignment_id": "job-1", "part_id": "p1", "finding_index": 0,
            "rule": "absence_of_record_does_not_settle_the_claim",
            "model_relation": "supports", "relation": "insufficient_or_unclear", "statement_ids": ["s1"]}])


if __name__ == "__main__":
    unittest.main()
