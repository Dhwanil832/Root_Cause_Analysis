"""Runs can be repeated: a seed reaches Ollama, document IDs do not change between
runs, every model call is recorded, and a recorded run can be replayed."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from cferp import CFERPWorkflow
from orchestration.model_recording import RecordingModel, ReplayMiss, load_exchanges, prompt_hash
from orchestration.v3_runtime import V3CaseRuntime
from piris import IncomingItem, InMemoryMaterialIndexer, IntakeEngine, ParserRouter
from tests.test_prompt_guard_and_folding import LEGACY_ROOT, Reply, ollama_client
from tests.test_v3_runtime import StubBridge


def shared_llm():
    sys.path.insert(0, str(LEGACY_ROOT))
    try:
        from shared.llm import client
    finally:
        sys.path.remove(str(LEGACY_ROOT))
    return client


class Scripted:
    """Stand-in model: replies depend only on the prompt; can be told to fail."""

    def __init__(self, fail_tasks=()):
        self.calls, self.asked, self.fail_tasks = [], [], set(fail_tasks)
        self.model = "scripted"

    def ask(self, task, system, payload):
        self.asked.append(task)
        if task in self.fail_tasks:
            raise shared_llm().ModelFailure(f"{task} refused")
        return {"task": task, "echo": payload.get("n")}


class NoLiveCalls:
    calls: list = []
    model = "none"

    def ask(self, *_):
        raise AssertionError("replay asked the live model")


class Seed(unittest.TestCase):
    def test_the_seed_is_sent_only_when_set(self):
        module = ollama_client()
        bodies = []

        def capture(request, timeout):
            bodies.append(json.loads(request.data))
            return Reply({"message": {"content": "{\"ok\": true}"}, "done_reason": "stop"})

        for seed in (7, None):
            with patch.object(module.urllib.request, "urlopen", side_effect=capture):
                module.OllamaChatModel("m", seed=seed).ask("t", "s", {})
        self.assertEqual(bodies[0]["options"]["seed"], 7)
        self.assertNotIn("seed", bodies[1].get("options", {}))

    def test_the_runtime_passes_the_seed_and_wraps_the_client_for_recording(self):
        sys.path.insert(0, str(LEGACY_ROOT))
        try:
            runtime = V3CaseRuntime.from_ollama("case", model="m", seed=3)
        finally:
            sys.path.remove(str(LEGACY_ROOT))
        self.assertIsInstance(runtime.model_client, RecordingModel)
        self.assertEqual(runtime.model_client.seed, 3)


class StableMaterialIds(unittest.TestCase):
    def material_ids(self, texts):
        workflow = CFERPWorkflow("case")
        runtime = V3CaseRuntime(workflow, IntakeEngine(parser=ParserRouter(), indexer=InMemoryMaterialIndexer()),
                                StubBridge(workflow))
        runtime.initialize_case(
            case_packet={"incident_summary": "x", "reported_claims": []},
            specialist_profiles=({"profile_id": "other", "cues": [], "direction": "Explore."},),
            initial_items=tuple(IncomingItem.text(f"E{i}", text, filename=f"E{i}.md")
                                for i, text in enumerate(texts)),
            received_at="2026-11-28T00:00:00Z")
        return {workflow.materials[m].content: m for m in runtime.intake_item_material_ids.values()}

    def test_the_same_document_gets_the_same_id_in_every_run_and_order(self):
        first = self.material_ids(["alpha report", "beta log"])
        again = self.material_ids(["beta log", "alpha report"])
        self.assertEqual(first, again)
        self.assertNotEqual(first["alpha report"], first["beta log"])
        self.assertTrue(all(m.startswith("mat_") and len(m) == 36 for m in first.values()))


class Recording(unittest.TestCase):
    def test_every_call_is_recorded_with_its_prompt_hash_reply_or_failure(self):
        model = RecordingModel(Scripted(fail_tasks={"bad"}))
        model.ask("a", "sys", {"n": 1})
        with self.assertRaises(shared_llm().ModelFailure):
            model.ask("bad", "sys", {"n": 2})
        first, second = model.exchanges
        self.assertEqual((first["task"], first["source"], first["output"]), ("a", "live", {"task": "a", "echo": 1}))
        self.assertEqual(first["prompt_sha256"], prompt_hash("sys", {"n": 1}))
        self.assertEqual(second["failure"], {"type": "ModelFailure", "message": "bad refused"})

    def test_the_prompt_hash_ignores_key_order_but_not_content(self):
        self.assertEqual(prompt_hash("s", {"a": 1, "b": 2}), prompt_hash("s", {"b": 2, "a": 1}))
        self.assertNotEqual(prompt_hash("s", {"a": 1}), prompt_hash("s", {"a": 2}))
        self.assertNotEqual(prompt_hash("s", {"a": 1}), prompt_hash("t", {"a": 1}))

    def test_other_attributes_come_from_the_real_client(self):
        self.assertEqual(RecordingModel(Scripted()).model, "scripted")


class Replay(unittest.TestCase):
    def recorded(self):
        model = RecordingModel(Scripted(fail_tasks={"bad"}))
        model.ask("a", "sys", {"n": 1})
        model.ask("a", "sys", {"n": 1})
        try:
            model.ask("bad", "sys", {"n": 2})
        except Exception:
            pass
        return json.loads(json.dumps({"model_exchanges": model.exchanges}))

    def test_replay_answers_from_the_recording_without_the_live_model(self):
        model = RecordingModel(NoLiveCalls(), load_exchanges(self.recorded()))
        self.assertEqual(model.ask("a", "sys", {"n": 1}), {"task": "a", "echo": 1})
        self.assertEqual(model.ask("a", "sys", {"n": 1}), {"task": "a", "echo": 1})
        self.assertEqual([e["source"] for e in model.exchanges], ["replay", "replay"])
        self.assertEqual(model.misses, [])

    def test_recorded_failures_are_raised_again(self):
        model = RecordingModel(NoLiveCalls(), load_exchanges(self.recorded()))
        with self.assertRaisesRegex(shared_llm().ModelFailure, "bad refused"):
            model.ask("bad", "sys", {"n": 2})

    def test_a_changed_prompt_stops_the_run_and_role_engines_cannot_absorb_it(self):
        model = RecordingModel(NoLiveCalls(), load_exchanges(self.recorded()))
        with self.assertRaises(ReplayMiss):
            try:
                model.ask("a", "sys", {"n": 99})
            except Exception:  # what the role engines do
                self.fail("ReplayMiss was caught as an ordinary exception")
        self.assertEqual(model.misses[0]["task"], "a")

    def test_identical_prompts_beyond_the_recorded_count_are_misses(self):
        model = RecordingModel(NoLiveCalls(), load_exchanges(self.recorded()))
        model.ask("a", "sys", {"n": 1})
        model.ask("a", "sys", {"n": 1})
        with self.assertRaises(ReplayMiss):
            model.ask("a", "sys", {"n": 1})

    def test_live_on_miss_asks_the_real_model_and_keeps_replaying_matches(self):
        live = Scripted()
        model = RecordingModel(live, load_exchanges(self.recorded()), on_miss="live")
        self.assertEqual(model.ask("new", "sys", {"n": 5}), {"task": "new", "echo": 5})
        model.ask("a", "sys", {"n": 1})
        self.assertEqual(live.asked, ["new"])
        self.assertEqual([e["source"] for e in model.exchanges], ["live", "replay"])
        self.assertEqual(len(model.misses), 1)

    def test_replayed_calls_are_counted_but_marked_as_not_performed(self):
        inner = Scripted()
        model = RecordingModel(inner, load_exchanges(self.recorded()))
        model.ask("a", "sys", {"n": 1})
        self.assertEqual(len(inner.calls), 1)
        self.assertFalse(inner.calls[0].actual_call_performed)

    def test_a_run_saved_before_recording_cannot_be_replayed(self):
        with self.assertRaisesRegex(ValueError, "no model_exchanges"):
            load_exchanges({"model_calls": []})


class Runner(unittest.TestCase):
    def test_the_runner_fixes_the_hash_seed_and_exposes_the_options(self):
        path = Path(__file__).resolve().parents[1] / "scripts" / "run_v3_closed_loop.py"
        spec = importlib.util.spec_from_file_location("run_v3_closed_loop_repeat", path)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        with patch.dict(runner.os.environ, {}, clear=True), patch.object(runner.os, "execv") as execv:
            runner._fix_hash_seed()
            self.assertEqual(runner.os.environ["PYTHONHASHSEED"], "0")
        execv.assert_called_once()
        with patch.dict(runner.os.environ, {"PYTHONHASHSEED": "5"}), patch.object(runner.os, "execv") as execv:
            runner._fix_hash_seed()
        execv.assert_not_called()


if __name__ == "__main__":
    unittest.main()
