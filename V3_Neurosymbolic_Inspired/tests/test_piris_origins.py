"""Origin records: the model copies each 'prepared from' sentence at Intake; code checks
the copy and matches the identifiers it names to the document that carries them."""
from __future__ import annotations

import unittest

from cferp.status import source_of
from piris import IncomingItem, IntakeEngine, InMemoryMaterialIndexer, ItemSuggestion, ParserRouter, resolve_origins
from piris.origins import checked_statements

from test_piris import assignment

WORKSHOP = ("Workshop tag VAL-17 is linked to local valve IV-RB3-17 on the removal docket. "
            "Seepage was seen with the handle at closed.")
RECAP = ("Prepared for the morning briefing from the hydraulic maintenance summary supplied on Day +3.\n"
         "The valve workshop found seepage with the isolation handle at closed.\n"
         "Prepared from workshop record VAL-17. No additional examination was conducted.")
OTHER = "Outage switching sheet UT-81. The B hydraulic supply was isolated at 11:10."
SAID = [{"quote": "Prepared from workshop record VAL-17.", "identifiers": ["VAL-17"]},
        {"quote": "Prepared for the morning briefing from the hydraulic maintenance summary supplied on Day +3.",
         "identifiers": []}]


def statements(mid="E16", text=RECAP, rows=SAID):
    return {mid: checked_statements(mid, text, rows)[0]}


class Checking(unittest.TestCase):
    def test_a_word_for_word_sentence_is_kept_with_its_offset(self):
        kept, dropped = checked_statements("E16", RECAP, SAID)
        self.assertEqual(dropped, [])
        self.assertEqual(kept[0].quote, "Prepared from workshop record VAL-17.")
        self.assertEqual(RECAP[kept[0].start_offset:][:len(kept[0].quote)], kept[0].quote)
        self.assertEqual(kept[0].identifiers, ("VAL-17",))

    def test_a_sentence_not_in_the_document_is_dropped_with_a_reason(self):
        kept, dropped = checked_statements("E16", RECAP, [{"quote": "Copied from VAL-17.", "identifiers": ["VAL-17"]}])
        self.assertEqual(kept, ())
        self.assertIn("not word for word", dropped[0])

    def test_an_identifier_not_in_its_sentence_is_dropped(self):
        kept, dropped = checked_statements("E16", RECAP, [{"quote": "Prepared from workshop record VAL-17.",
                                                          "identifiers": ["VAL-99"]}])
        self.assertEqual(kept, ())
        self.assertIn("VAL-99", dropped[0])


class Matching(unittest.TestCase):
    def test_the_identifier_is_matched_to_the_document_that_carries_it(self):
        result = resolve_origins({"E08": WORKSHOP, "E16": RECAP, "E10": OTHER}, statements())
        self.assertEqual(result.origins, {"E16": "E08"})
        self.assertEqual(source_of("E16", result.origins), "E08")

    def test_an_origin_that_names_no_identifier_is_reported_not_matched(self):
        result = resolve_origins({"E08": WORKSHOP, "E16": RECAP}, statements())
        self.assertEqual(len(result.unnamed), 1)
        self.assertIn("morning briefing", result.unnamed[0].quote)

    def test_without_the_models_sentences_nothing_is_read_from_the_text(self):
        self.assertEqual(resolve_origins({"E08": WORKSHOP, "E16": RECAP}).origins, {})

    def test_a_longer_code_containing_the_identifier_does_not_match(self):
        result = resolve_origins({"X": "Valve IV-RB3-17 and record VAL-170.", "E16": RECAP}, statements())
        self.assertEqual(result.origins, {})
        self.assertEqual(result.unresolved, (("E16", "VAL-17"),))

    def test_two_documents_carrying_it_are_ambiguous_and_not_matched(self):
        result = resolve_origins({"A": WORKSHOP, "B": "Bench sheet for VAL-17.", "E16": RECAP}, statements())
        self.assertEqual(result.origins, {})
        self.assertEqual(result.ambiguous, (("E16", "VAL-17", ("A", "B")),))

    def test_two_recaps_of_the_same_record_do_not_match_each_other(self):
        copy = "Copied from record VAL-17 for the file."
        given = {**statements(), **statements("E17", copy, [{"quote": copy, "identifiers": ["VAL-17"]}])}
        result = resolve_origins({"E08": WORKSHOP, "E16": RECAP, "E17": copy}, given)
        self.assertEqual(result.origins, {"E16": "E08", "E17": "E08"})


class Reader:
    """Stand-in Intake model: reports the origin sentences it is told about, per item."""

    def __init__(self, said):
        self.said, self.calls = said, []

    def interpret(self, items, requests):
        self.calls.append(items)
        return tuple(ItemSuggestion(i.item_id, "document", (), "", tuple(self.said.get(i.item_id, ())))
                     for i in items)


class ArrivalOrder(unittest.TestCase):
    def setUp(self):
        self.reader = Reader({"E16": SAID, "BAD": [{"quote": "Not in the text.", "identifiers": []}]})
        self.engine = IntakeEngine(parser=ParserRouter(), indexer=InMemoryMaterialIndexer(), interpreter=self.reader)

    def submit(self, sub, item_id, text, **kw):
        result = self.engine.run(assignment(sub, [IncomingItem.text(item_id, text, filename=f"{item_id}.md", **kw)]))
        return result

    def test_a_recap_that_arrives_first_is_matched_once_its_original_arrives(self):
        recap = self.submit("s1", "E16", RECAP).event.item_records[0].material_id
        self.assertEqual(self.engine.case_origins("case-1").unresolved, ((recap, "VAL-17"),))
        workshop = self.submit("s2", "E08", WORKSHOP).event.item_records[0].material_id
        self.assertEqual(self.engine.case_origins("case-1").origins, {recap: workshop})

    def test_either_order_gives_the_same_map(self):
        workshop = self.submit("s1", "E08", WORKSHOP).event.item_records[0].material_id
        recap = self.submit("s2", "E16", RECAP).event.item_records[0].material_id
        self.assertEqual(self.engine.case_origins("case-1").origins, {recap: workshop})

    def test_a_document_with_declared_kind_and_request_is_still_read_for_origins(self):
        self.submit("s1", "E16", RECAP, declared_kind="report", declared_request_id="req-1")
        self.assertEqual([i.item_id for i in self.reader.calls[0]], ["E16"])
        self.assertTrue(self.engine.case_origins("case-1").statements)

    def test_a_miscopied_sentence_is_dropped_and_reported(self):
        result = self.submit("s1", "BAD", OTHER)
        self.assertIn("BAD:origin quote is not word for word in the document", result.diagnostics)
        self.assertEqual(self.engine.case_origins("case-1").statements, ())



class Wiring(unittest.TestCase):
    def test_the_intake_model_call_parses_origins(self):
        from piris import AskIntakeInterpreter
        from piris.contracts import InterpretationRequest
        def ask(task, system, payload):
            self.assertIn("In origins, list each sentence", system)
            return {"items": [{"item_id": "E16", "suggested_kind": "recap", "request_ids": [], "note": "",
                               "origins": SAID[:1]}]}
        out, = AskIntakeInterpreter(ask).interpret((InterpretationRequest("E16", "", "text/plain", "", RECAP),), ())
        self.assertEqual(out.origins, tuple(SAID[:1]))

    def test_recorded_sentences_reach_the_leads_material(self):
        from orchestration.v3_runtime import V3CaseRuntime
        engine = IntakeEngine(parser=ParserRouter(), indexer=InMemoryMaterialIndexer(), interpreter=Reader({"E16": SAID}))
        result = engine.run(assignment("s1", [IncomingItem.text("E16", RECAP, filename="E16.md")]))
        material, = result.materials
        lead = V3CaseRuntime._to_lead_material(material, related_need_ids=(), related_claim_ids=())
        self.assertEqual(lead.metadata["origin_statements"][0]["identifiers"], ["VAL-17"])


if __name__ == "__main__":
    unittest.main()
