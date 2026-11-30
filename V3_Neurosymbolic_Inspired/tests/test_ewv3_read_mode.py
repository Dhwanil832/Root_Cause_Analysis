"""Read mode: the model reads every available passage; code only keeps the books."""
from __future__ import annotations

import unittest

from ewv3 import AnswerSlot, EvidenceWorkerEngine, InformationNeed, InMemoryRetriever
from ewv3.config import WorkerConfig
from ewv3.contracts import Coverage
from ewv3.proposal import ArchiveEvidencePlanner
from ewv3.prompts import EWV3_TASK_SCHEMAS
from tests.test_ewv3 import ScriptedPlanner, make_assignment, make_source

READ = WorkerConfig(retrieval_mode="read")
NEEDS = (InformationNeed("n1", "The heart arteries were narrowed.", (
    AnswerSlot("s1", "coronary angiography result"),
    AnswerSlot("s2", "serum potassium level"),
)),)
ANGIO = make_source("A1", "Coronary Angiography: 10% stenosis in the LAD. No stenosis in the circumflex.")
LAB = make_source("L2", "Serum potassium: 4.6 mEq/L (normal).")


class Reader(ScriptedPlanner):
    """Picks passages by their text, the way a model would; records what it was shown."""

    def __init__(self, picks=None, fail=False, raw=None):
        super().__init__()
        self.picks, self.fail, self.raw = picks or {}, fail, raw
        self.read_calls = []

    def read_passages(self, assignment, documents, questions):
        self.read_calls.append((documents, questions))
        if self.fail:
            raise RuntimeError("model down")
        if self.raw is not None:
            return self.raw
        rows = []
        for q in questions:
            passages = [{"passage_id": p["passage_id"], "grade": grade, "role": role}
                        for doc in documents for p in doc["passages"]
                        for needle, (grade, role) in self.picks.get(q["slot_id"], {}).items()
                        if needle in p["text"]]
            rows.append({"slot_id": q["slot_id"], "passages": passages})
        return {"questions": rows}


def run(planner, sources=(ANGIO, LAB), config=READ, needs=NEEDS):
    return EvidenceWorkerEngine(planner, InMemoryRetriever(), config=config).run(
        make_assignment(sources, needs=needs))


class ReadMode(unittest.TestCase):
    def test_every_passage_is_shown_once_and_no_queries_are_planned(self):
        planner = Reader()
        result = run(planner)
        (documents, questions), = planner.read_calls
        texts = [p["text"] for doc in documents for p in doc["passages"]]
        self.assertTrue(any("10% stenosis" in t for t in texts))
        self.assertTrue(any("potassium" in t for t in texts))
        self.assertEqual(len({p["passage_id"] for doc in documents for p in doc["passages"]}), len(texts))
        self.assertEqual([q["slot_id"] for q in questions], ["s1", "s2"])
        self.assertEqual(planner.query_calls, 0)
        self.assertEqual(result.resource_usage["query_calls"], 0)
        self.assertEqual(result.resource_usage["retriever_version"], EvidenceWorkerEngine.READ_VERSION)

    def test_a_passage_sharing_no_words_with_the_question_can_still_be_picked(self):
        result = run(Reader({"s1": {"10% stenosis": (3, "answers")}}))
        slot = next(r for r in result.slot_results if r.slot_id == "s1")
        self.assertEqual(slot.coverage, Coverage.CANDIDATE_FOUND)
        link, = slot.candidate_links
        self.assertIn("10% stenosis", link.exact_text)
        self.assertEqual(ANGIO.text[link.start_offset:link.end_offset], link.exact_text)
        self.assertEqual((link.channel, link.structural_context["reader_grade"],
                          link.structural_context["reader_role"]), ("model_read", 3, "answers"))
        self.assertEqual(result.status, "ready_for_assessor")

    def test_a_slot_with_nothing_relevant_says_everything_was_read(self):
        result = run(Reader({"s1": {"10% stenosis": (3, "answers")}}))
        slot = next(r for r in result.slot_results if r.slot_id == "s2")
        self.assertEqual(slot.coverage, Coverage.NO_MATCH_IN_SCOPE)
        self.assertIn("every available passage was read", slot.reason)

    def test_unknown_or_duplicate_passage_ids_and_slots_are_ignored_and_counted(self):
        planner = Reader(raw={"questions": [
            {"slot_id": "s1", "passages": [{"passage_id": "D9#99", "grade": 3, "role": "answers"}]},
            {"slot_id": "nope", "passages": []},
        ]})
        result = run(planner)
        self.assertFalse(any(r.candidate_links for r in result.slot_results))
        self.assertTrue(any("2 returned entries ignored" in d for d in result.diagnostics))

    def test_a_question_answered_by_a_grade_three_passage_is_not_requested_again(self):
        planner = Reader({"s1": {"10% stenosis": (3, "answers")}})
        run(planner)
        self.assertNotIn("s1", [row["slot_id"] for row in planner.request_summaries])
        self.assertIn("s2", [row["slot_id"] for row in planner.request_summaries])

    def test_links_are_ordered_by_grade_and_capped_per_slot(self):
        sources = [make_source(f"X{i}", f"Finding number {i}.") for i in range(5)]
        picks = {"s1": {f"number {i}": ((3, "answers") if i == 4 else (2, "background")) for i in range(5)}}
        result = run(Reader(picks), sources=sources,
                     config=WorkerConfig(retrieval_mode="read", max_assessed_per_slot=3))
        links = next(r for r in result.slot_results if r.slot_id == "s1").candidate_links
        self.assertEqual(len(links), 3)
        self.assertEqual(links[0].source_id, "X4")

    def test_passages_over_the_budget_are_read_in_several_calls(self):
        sources = [make_source(f"B{i}", ("Long record line about item %d. " % i) * 20) for i in range(4)]
        planner = Reader()
        run(planner, sources=sources, config=WorkerConfig(retrieval_mode="read", read_budget_tokens=1200))
        self.assertGreater(len(planner.read_calls), 1)
        shown = [p["passage_id"] for documents, _q in planner.read_calls for doc in documents
                 for p in doc["passages"]]
        self.assertEqual(len(shown), len(set(shown)))

    def test_too_many_calls_fall_back_to_word_search_and_say_so(self):
        sources = [make_source(f"B{i}", ("Long record line about item %d. " % i) * 60) for i in range(6)]
        planner = Reader()
        result = run(planner, sources=sources,
                     config=WorkerConfig(retrieval_mode="read", read_budget_tokens=1200, max_read_calls=1))
        self.assertEqual(planner.read_calls, [])
        self.assertEqual(planner.query_calls, 1)
        self.assertTrue(any("exceed the reading budget" in d for d in result.diagnostics))

    def test_a_failed_reading_call_is_a_generation_failure(self):
        result = run(Reader(fail=True))
        self.assertEqual(result.status, "generation_failed")
        self.assertTrue(any("model down" in d for d in result.diagnostics))

    def test_a_planner_without_reading_uses_search_and_says_so(self):
        planner = ScriptedPlanner()
        result = run(planner)
        self.assertEqual(planner.query_calls, 1)
        self.assertTrue(any("no read_passages" in d for d in result.diagnostics))

    def test_search_mode_never_reads(self):
        planner = Reader()
        run(planner, config=WorkerConfig())
        self.assertEqual(planner.read_calls, [])
        self.assertEqual(planner.query_calls, 1)


class Wiring(unittest.TestCase):
    def test_the_reading_task_has_a_structured_output_schema(self):
        self.assertIn("ewv3_read_passages", EWV3_TASK_SCHEMAS)

    def test_the_archive_planner_sends_the_reading_task(self):
        class Model:
            calls = []

            def ask(self, task, system, payload):
                self.seen = (task, payload)
                return {"questions": []}

        model = Model()
        ArchiveEvidencePlanner(model).read_passages(make_assignment([LAB]), [{"document_id": "D1"}], [{"slot_id": "s1"}])
        self.assertEqual(model.seen[0], "ewv3_read_passages")
        self.assertEqual(model.seen[1]["documents"], [{"document_id": "D1"}])

    def test_bad_retrieval_mode_is_refused(self):
        with self.assertRaises(ValueError):
            WorkerConfig(retrieval_mode="vibes")


if __name__ == "__main__":
    unittest.main()
