"""Synthetic tests only: artificial non-medical labels (alpha/beta/...), no study data of any kind.
Run from evaluation/studyB/scoring:  python3 -m unittest discover -s tests -t .
Set RCA_UPSTREAM_JUDGE=<path to upstream evaluate_Medical.py> to enable the byte-equivalence test."""
import csv
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rcascore import analyze, calibration, contract, extract, judge, reports, stats, transfer  # noqa: E402
from rcascore.journal import Journal  # noqa: E402

CFG = {"model": "m", "temperature": 1, "num_predict": 64, "num_ctx": 512, "base_url": "http://localhost:11434", "timeout_s": 5}


def reply(label_text):
    return json.dumps({"message": {"role": "assistant", "content": label_text}}).encode()


GOOD = "Group 1:\n1. Case 1 - Alpha: score {};"


class Contract(unittest.TestCase):
    def test_aggregate_examples(self):
        a = contract.aggregate
        self.assertEqual(a([0, 1, 2, 2, 2])["median"], 2)
        self.assertEqual(a([0, 0, 2, 2, None])["median"], 0)       # four valid: lower middle
        self.assertFalse(a([1, 2, None, None, None])["scorable"])
        self.assertIsNone(a([1, 2, None, None, None])["median"])
        self.assertEqual(a([0, 1, 1, None, None])["median"], 1)
        self.assertEqual(a([2, 2, 2, 2, 2])["unanimous"], True)

    def test_parser(self):
        p = contract.parse_reply
        self.assertEqual(p(GOOD.format(2)), (2, "ok"))
        self.assertEqual(p("Group 1:\n1. Case 1 - Alpha: **score 1**;")[0], 1)
        for bad, why in [("", "empty_reply"), ("no label here", "no_score_line"),
                         (GOOD.format(3), "label_out_of_contract"), (GOOD.format("1/2"), "label_out_of_contract"),
                         (GOOD.format(2) + "\n" + GOOD.format(1), "multiple_score_lines"),
                         ("1. Case 1 - Alpha: score 1 or score 2;", "multiple_scores_in_line"),
                         ("1. Case 2 - Alpha: score 2;", "no_score_line")]:
            self.assertEqual(p(bad), (None, why), bad)

    def test_parser_v2_label_only_form(self):
        v1, v2 = lambda c: contract.parse_reply(c, "strict_v1"), lambda c: contract.parse_reply(c, "format_tolerant_v2")
        for c, want in [("Group 1:\n1. Case 1 - Bone cancer: 1", 1), ("Group 1:\n1. Case 1 - Primary hypertension: 2", 2),
                        ("1. Case 1 - Stage 2 disease: 0;", 0), ("1. Case 1 - Alpha: **2**", 2), (GOOD.format(2), 2)]:
            self.assertEqual(v2(c)[0], want, c)
        self.assertIsNone(v1("Group 1:\n1. Case 1 - Bone cancer: 1")[0])          # strict_v1 behaviour preserved
        for bad, why in [("1. Case 1 - Alpha: 3", "label_out_of_contract"), ("1. Case 1 - Alpha: 1 or 2", "no_score_line"), ("1. Case 1 - Alpha: 1/2", "label_out_of_contract"),
                         ("1. Case 1 - Alpha: 1\n1. Case 1 - Alpha: 2", "multiple_score_lines"), ("1. Case 1 - Alpha: 1\n" + GOOD.format(2), "multiple_score_lines"),
                         ("", "empty_reply"), ("Case 1 had no label", "no_score_line")]:
            self.assertEqual(v2(bad), (None, why), bad)

    def test_pair_agreement(self):
        self.assertEqual(contract.pair_agreement([1, 1, 2, None, None]), (1, 3))

    def test_render_matches_upstream_file(self):
        """No execution of downloaded code: compare source text and AST literals of the pinned upstream file."""
        import ast
        up = os.environ.get("RCA_UPSTREAM_JUDGE")
        if not up or not Path(up).exists():
            self.skipTest("set RCA_UPSTREAM_JUDGE to the pinned upstream evaluate_Medical.py")
        src = Path(up).read_text(encoding="utf-8")
        sysp = [n.value.value for n in ast.parse(src).body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "system_prompt"][0]
        self.assertEqual(sysp, contract.SYSTEM_PROMPT)
        for frag in ['Group {group_idx // group_size + 1} (Cases {start+1} to {end}):', "Here is the student’s answers for this group:",
                     'user_prompt += f"{i}. Case {start+i}: {stu_ans}\\n"', "Here is the reference diagnoses for this group:",
                     'user_prompt += f"{i}. Case {start+i}: {ref_ans}\\n"', 'df["prediction"] + ", " + df["report"]', "temperature = 1", "max_tokens = 8192"]:
            self.assertIn(frag, src)
        self.assertEqual(contract.render_user_prompt(" A ", " B ", " C "),
            "\nGroup 1 (Cases 1 to 1):\nHere is the student’s answers for this group:\n1. Case 1: A, B\n"
            "\nHere is the reference diagnoses for this group:\n1. Case 1: C\n")


class Stats(unittest.TestCase):
    def test_wilson(self):
        self.assertIsNone(stats.wilson(0, 0))
        lo, hi = stats.wilson(0, 10)
        self.assertEqual(lo, 0.0); self.assertAlmostEqual(hi, 0.2775, 3)
        lo, hi = stats.wilson(10, 10)
        self.assertEqual(hi, 1.0); self.assertAlmostEqual(lo, 0.7225, 3)
        lo, hi = stats.wilson(5, 10)
        self.assertAlmostEqual(lo, 0.2366, 3); self.assertAlmostEqual(hi, 0.7634, 3)

    def test_mcnemar(self):
        self.assertEqual(stats.mcnemar_exact(0, 0), 1.0)
        self.assertAlmostEqual(stats.mcnemar_exact(5, 0), 2 / 32)
        self.assertAlmostEqual(stats.mcnemar_exact(3, 3), 1.0)
        self.assertAlmostEqual(stats.mcnemar_exact(8, 2), 2 * (1 + 10 + 45) / 1024)

    def test_holm(self):
        self.assertEqual(stats.holm([0.01, 0.04]), [0.02, 0.04])
        self.assertEqual(stats.holm([0.04, 0.01]), [0.04, 0.02])
        a = stats.holm([0.03, 0.04])      # monotone enforcement: 0.06 then max(0.06, 0.04)
        self.assertEqual(a, [0.06, 0.06])
        self.assertEqual(stats.holm([0.01, None]), [0.02, None])  # planned family size kept

    def test_contrast_and_bounds(self):
        rows = [("c1", 1, 0), ("c2", 1, 1), ("c3", 0, 1), ("c4", 0, 0), ("c5", 1, None), ("c6", None, None)]
        r = stats.contrast(rows)
        self.assertEqual((r["n11"], r["n10"], r["n01"], r["n00"], r["paired_n"], r["excluded_unresolved"]), (1, 1, 1, 1, 4, 2))
        self.assertEqual(r["risk_difference"], 0.0)
        # worst: c1 1, c2 0, c3 -1, c4 0, c5 (1-1)=0, c6 -1 => -1/6 ; best: 1,0,-1,0,1,1 => 2/6
        self.assertAlmostEqual(r["rd_bound_worst"], -1 / 6); self.assertAlmostEqual(r["rd_bound_best"], 2 / 6)

    def test_bootstrap_repeatable_and_order_independent(self):
        pairs = [(f"c{i}", i % 2, (i // 2) % 2) for i in range(20)]
        a = stats.bootstrap_rd(pairs, 500); b = stats.bootstrap_rd(list(reversed(pairs)), 500)
        self.assertEqual(a, b)
        self.assertLessEqual(a[0], a[1])
        self.assertIsNone(stats.bootstrap_rd([]))

    def test_quantile_linear(self):
        self.assertEqual(stats.quantile_linear([0, 10], 0.25), 2.5)


def make_study(root: Path):
    """Synthetic execution folder. Cases c1..c5 with arm B3 and P; answers are artificial strings."""
    (root / "runs").mkdir(parents=True)
    plan, att = [], []
    specs = {  # run_id: (status, final_response dict or None or 'bad')
        "c1__B3__r0": ("completed", {"answer": "alpha", "report": "r", "status": "answer"}),
        "c2__B3__r0": ("completed_no_answer", {"answer": "", "report": "partial board only", "status": "insufficient"}),
        "c3__B3__r0": ("completed", {"answer": "Unable to determine", "report": "", "status": "insufficient"}),
        "c4__B3__r0": ("failed", None),
        "c5__B3__r0": ("completed", "bad"),
        "c1__P__r0": ("failed", None),
    }
    for i, (rid, (st, fin)) in enumerate(specs.items()):
        plan.append({"order": i, "run_id": rid, "case_id": rid.split("__")[0], "arm": rid.split("__")[1], "repeat_index": 0})
        att.append({"order": i, "run_id": rid, "case_id": rid.split("__")[0], "arm": rid.split("__")[1], "repeat_index": 0, "attempt": 1,
                    "status": st, "exit_code": 0, "operational_stop": "x", "elapsed_s": 1, "started": "", "ended": ""})
        (root / "runs" / rid).mkdir()
        if fin == "bad":
            (root / "runs" / rid / "final_response.json").write_text("{not json")
        elif fin is not None:
            (root / "runs" / rid / "final_response.json").write_text(json.dumps(fin))
    plan.append({"order": 9, "run_id": "c9__B3__r0", "case_id": "c9", "arm": "B3", "repeat_index": 0})  # planned, never attempted
    for name, rows in (("run_plan.csv", plan), ("attempts.csv", att)):
        with open(root / name, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)


class Extraction(unittest.TestCase):
    def test_classes_and_no_fabrication(self):
        with tempfile.TemporaryDirectory() as d:
            st = Path(d) / "exec"; make_study(st)
            rows = {r["run_id"]: r for r in extract.run_extraction(st, {"c2"}, Path(d) / "out.jsonl")}
            self.assertEqual(rows["c1__B3__r0"]["endpoint_class"], "assessable")
            self.assertEqual(rows["c2__B3__r0"]["endpoint_class"], "no_assessable_prediction")   # report alone never substitutes
            self.assertEqual(rows["c2__B3__r0"]["stratum"], "exposed")
            self.assertEqual(rows["c3__B3__r0"]["endpoint_class"], "assessable")                 # explicit abstention text sent as emitted
            self.assertTrue(rows["c3__B3__r0"]["abstention_flag"])
            self.assertEqual(rows["c4__B3__r0"]["endpoint_class"], "no_assessable_prediction")   # crash, valid attempt
            self.assertEqual(rows["c5__B3__r0"]["endpoint_class"], "ambiguous_review_required")
            self.assertEqual(rows["c1__P__r0"]["endpoint_class"], "no_assessable_prediction")    # schema crash analogue
            self.assertEqual(rows["c9__B3__r0"]["endpoint_class"], "not_attempted")
            self.assertTrue(rows["c4__B3__r0"]["exit_code"] == "0" and not rows["c4__B3__r0"]["runtime_failure_flag"])   # status alone is not a failure flag
            (st / "runs" / "c1__B3__r0" / "errors.jsonl").write_text('{"e":1}\n')
            r1 = {r["run_id"]: r for r in extract.run_extraction(st, set(), Path(d) / "out2.jsonl")}["c1__B3__r0"]
            self.assertTrue(r1["runtime_failure_flag"]); self.assertEqual(r1["endpoint_class"], "assessable")    # crash flag never discards a real answer

    def test_schedule_determinism_and_shape(self):
        with tempfile.TemporaryDirectory() as d:
            st = Path(d) / "exec"; make_study(st)
            rows = extract.run_extraction(st, set(), Path(d) / "o.jsonl")
            refs = {f"c{i}": f"ref{i}" for i in range(1, 10)}
            s1, i1 = extract.build_schedule(rows, refs, CFG, "evalX")
            s2, _ = extract.build_schedule(rows, refs, CFG, "evalX")
            self.assertEqual(s1, s2)
            self.assertEqual(len(s1), 10)                      # 2 assessable predictions x 5; no slots for non-answers
            self.assertEqual({s["seed"] for s in s1}, {0, 1, 2, 3, 4})
            self.assertTrue(all(s["opaque_id"] not in s["run_id"] for s in s1))
            s3, _ = extract.build_schedule(rows, refs, CFG, "evalY")
            self.assertNotEqual({s["opaque_id"] for s in s1}, {s["opaque_id"] for s in s3})   # separate roots/IDs

    def test_endpoint_rules(self):
        rows = [{"run_id": "r1", "case_id": "c1", "arm": "B3", "stratum": "unseen", "native_status": "completed", "abstention_flag": False, "endpoint_class": "assessable"},
                {"run_id": "r2", "case_id": "c2", "arm": "B3", "stratum": "unseen", "native_status": "failed", "abstention_flag": False, "endpoint_class": "no_assessable_prediction"},
                {"run_id": "r3", "case_id": "c3", "arm": "B3", "stratum": "unseen", "native_status": "completed", "abstention_flag": False, "endpoint_class": "assessable"},
                {"run_id": "r4", "case_id": "c4", "arm": "B3", "stratum": "unseen", "native_status": "completed", "abstention_flag": False, "endpoint_class": "assessable"},
                {"run_id": "r5", "case_id": "c5", "arm": "B3", "stratum": "unseen", "native_status": "x", "abstention_flag": False, "endpoint_class": "not_attempted"}]
        aggs = {"o1": contract.aggregate([2, 2, 1, 2, 2]), "o3": contract.aggregate([1, None, None, None, None])}
        ep = {e["run_id"]: e for e in extract.endpoint_rows(rows, aggs, {"r4": {"status": "quarantine", "reason": "synthetic"}}, {"r1": "o1", "r3": "o3"})}
        self.assertEqual((ep["r1"]["endpoint_status"], ep["r1"]["exact"], ep["r1"]["relevant"]), ("judged", 1, 1))
        self.assertEqual((ep["r2"]["exact"], ep["r2"]["ordinal"]), (0, None))               # known failure: endpoint 0, ordinal NA
        self.assertEqual((ep["r3"]["endpoint_status"], ep["r3"]["exact"]), ("judge_unscorable", None))  # unknown, not zero
        self.assertEqual((ep["r4"]["endpoint_status"], ep["r4"]["exact"]), ("quarantined", None))
        self.assertIsNone(ep["r5"]["exact"])


class JournalResume(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory(); self.root = Path(self.d.name)
        (self.root / "in").mkdir()
        self.slots = []
        for o in ("oa", "ob"):
            inp = {"system": "S", "user": f"U-{o}"}
            (self.root / "in" / f"{o}.json").write_text(json.dumps(inp))
            for k in range(1, 6):
                body = judge.build_body(CFG, "S", f"U-{o}", k - 1)
                self.slots.append({"slot_id": f"{o}-{k}", "opaque_id": o, "call_index": k, "seed": k - 1, "request_hash": judge.request_hash(body), "ord": len(self.slots)})

    def tearDown(self):
        self.d.cleanup()

    def fake(self, log, labels=None):
        def call(cfg, body):
            log.append(body["options"]["seed"] if "seed" in body["options"] else None)
            return "ok", reply(GOOD.format((labels or {}).get(len(log), 2))), 0.0
        return call

    def test_full_run_then_idempotent_resume(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots); log = []
        j.reconcile(); judge.run_slots(j, CFG, self.root / "in", 10, call=self.fake(log))
        self.assertEqual(j.counts(), {"completed_valid": 10}); self.assertEqual(len(log), 10)
        j.close()
        j = Journal(self.root / "j"); j.load_schedule(self.slots); j.reconcile()
        judge.run_slots(j, CFG, self.root / "in", 10, call=self.fake(log))
        self.assertEqual(len(log), 10)                                   # duplicate resume: no new calls
        j.close()

    def test_after_send_before_reply_never_recalled(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        j.start("oa-1")                                                   # crash right after in_flight, nothing written
        j.close()
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        self.assertEqual(j.reconcile()["interrupted_unknown"], 1)
        log = []; judge.run_slots(j, CFG, self.root / "in", 10, call=self.fake(log))
        self.assertEqual(len(log), 9)
        self.assertEqual(j.counts()["interrupted_unknown"], 1)
        self.assertIsNone(j.labels_by_opaque()["oa"][1])                  # counted invalid, partial kept
        j.close()

    def test_reply_before_status_finalized_without_recall(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        j.start("ob-3"); j.write_reply("ob-3", reply(GOOD.format(1)))     # crash before status commit
        j.close()
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        self.assertEqual(j.reconcile()["finalized_from_file"], 1)
        self.assertEqual(j.labels_by_opaque()["ob"][3], 1)
        j.close()

    def test_before_send_resumes_same_slot(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots); j.reconcile()      # never started: still planned
        log = []; judge.run_slots(j, CFG, self.root / "in", 10, call=self.fake(log))
        self.assertEqual(j.counts(), {"completed_valid": 10}); j.close()

    def test_connection_refused_pauses_and_requeues(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        n = {"i": 0}
        def call(cfg, body):
            n["i"] += 1
            if n["i"] == 3:
                return "error", {"kind": "urlerror", "detail": "refused", "request_not_sent": True}, 0.0
            return "ok", reply(GOOD.format(2)), 0.0
        judge.run_slots(j, CFG, self.root / "in", 10, call=call)
        c = j.counts(); self.assertEqual(c["completed_valid"], 2); self.assertEqual(c["planned"], 8)   # paused, nothing lost
        j.close()

    def test_timeout_is_failed_not_retried(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        def call(cfg, body): return "error", {"kind": "timeout", "detail": "t", "request_not_sent": False}, 0.0
        judge.run_slots(j, CFG, self.root / "in", 10, call=call)
        self.assertEqual(j.counts(), {"failed": 10}); j.close()

    def test_invalid_reply_kept_not_reasked(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        calls = []
        def call(cfg, body): calls.append(1); return "ok", reply("I cannot decide."), 0.0
        judge.run_slots(j, CFG, self.root / "in", 10, call=call)
        self.assertEqual(len(calls), 10); self.assertEqual(j.counts(), {"completed_invalid": 10}); j.close()

    def test_competing_launcher_refused(self):
        j = Journal(self.root / "j")
        with self.assertRaises(SystemExit):
            Journal(self.root / "j")
        j.close()

    def test_schedule_change_after_first_load_refused(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        bad = [dict(self.slots[0], request_hash="x")] + self.slots[1:]
        with self.assertRaises(SystemExit):
            j.load_schedule(bad)
        j.close()

    def test_request_hash_mismatch_blocks_call(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        (self.root / "in" / "oa.json").write_text(json.dumps({"system": "S", "user": "tampered"}))
        log = []; judge.run_slots(j, CFG, self.root / "in", 10, call=self.fake(log))
        self.assertEqual(len(log), 5)                                    # only ob ran
        self.assertEqual(j.counts()["failed"], 5); j.close()

    def test_budget_guard(self):
        j = Journal(self.root / "j"); j.load_schedule(self.slots)
        with self.assertRaises(SystemExit):
            judge.run_slots(j, CFG, self.root / "in", 9, call=self.fake([]))
        j.close()

    def test_non_local_provider_refused(self):
        with self.assertRaises(SystemExit):
            judge.check_model(dict(CFG, base_url="https://example.invalid", model_digest="x"))


class Analysis(unittest.TestCase):
    def ep(self, arm, case, exact, strat="unseen", status="judged"):
        return {"run_id": f"{case}__{arm}", "case_id": case, "arm": arm, "stratum": strat, "endpoint_status": status,
                "ordinal": None if exact is None else (2 if exact else 0), "exact": exact, "relevant": exact}

    def test_per_execution_only_and_holm_family(self):
        ep = []
        for i in range(10):
            ep += [self.ep("B3", f"c{i}", 1), self.ep("B0", f"c{i}", 0), self.ep("P", f"c{i}", 0 if i < 5 else None, status="judge_unscorable" if i >= 5 else "judged")]
        res = analyze.paired(ep, "exact")
        prim = {r["contrast"]: r for r in res if r["stratum"] == "unseen_primary" and r["tier"] == "primary"}
        self.assertEqual(prim["B3_vs_B0"]["n10"], 10)
        self.assertEqual(prim["B3_vs_P"]["paired_n"], 5); self.assertEqual(prim["B3_vs_P"]["excluded_unresolved"], 5)
        self.assertAlmostEqual(prim["B3_vs_B0"]["holm_p"], min(1, 2 * max(prim["B3_vs_B0"]["mcnemar_p"], 0)) if prim["B3_vs_B0"]["mcnemar_p"] < prim["B3_vs_P"]["mcnemar_p"] else prim["B3_vs_B0"]["mcnemar_p"])
        self.assertNotIn("B3_vs_B1", prim)                              # absent arms do not create contrasts

    def test_rates_use_planned_denominator(self):
        ep = [self.ep("B3", "c1", 1), self.ep("B3", "c2", 0, status="no_assessable_prediction_known_failure"), self.ep("B3", "c3", None, status="judge_unscorable")]
        r = [x for x in analyze.arm_rates(ep) if x["arm"] == "B3" and x["stratum"] == "all_descriptive"][0]
        self.assertEqual((r["planned_N"], r["successes"], r["known_evaluable_n"], r["unresolved_n"]), (3, 1, 2, 1))
        self.assertEqual((r["worst_bound"], r["best_bound"]), (round(1 / 3, 4), round(2 / 3, 4)))
        self.assertEqual(r["answer_only_n"], 1)


class Calibration(unittest.TestCase):
    def anchors(self, n=30):
        return [{"anchor_id": f"a{i}", "prediction": "p", "report": "r", "reference": "x", "expected": [2, 1, 0][i % 3]} for i in range(n)]

    def labels(self, anchors, fn):
        from rcascore.util import sha256_bytes
        return {sha256_bytes(f"cal:20261128:{a['anchor_id']}".encode())[:16]: {k: fn(a, k) for k in range(1, 6)} for a in anchors}

    def test_perfect(self):
        a = self.anchors(); r = calibration.report(a, self.labels(a, lambda x, k: x["expected"]))
        self.assertFalse(r["weak_calibration"]); self.assertEqual(r["aggregate_agreement"], "30/30")

    def test_flags(self):
        a = self.anchors(); r = calibration.report(a, self.labels(a, lambda x, k: None if x["expected"] == 0 else x["expected"]))
        self.assertTrue(r["weak_calibration"])
        self.assertTrue(any(c.startswith("class_0") for c in r["triggered_conditions"]))
        self.assertTrue(any("valid_call_coverage" in c for c in r["triggered_conditions"]))
        r2 = calibration.report(self.anchors(20), {})
        self.assertTrue(any("fewer_than_30" in c for c in r2["triggered_conditions"]))

    def test_overlap_check_returns_ids_only(self):
        a = [{"anchor_id": "a1", "prediction": "Alphaitis", "reference": "Betaosis"}, {"anchor_id": "a2", "prediction": "zzz", "reference": "qqq"}]
        self.assertEqual(calibration.overlap_with_references(a, {"c": "Alphaitis"}), [("a1", "prediction")])


class DataNotTracked(unittest.TestCase):
    def test_ignored_dirs_not_trackable(self):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(["git", "init", "-q", d], check=True)
            Path(d, ".gitignore").write_text("rca_gos_eval/\nrca_gos_scoring/\n")
            for p in ("rca_gos_eval/x.txt", "rca_gos_scoring/y.txt"):
                Path(d, p).parent.mkdir(exist_ok=True); Path(d, p).write_text("q")
            self.assertEqual(subprocess.run(["git", "-C", d, "add", "-A", "--dry-run"], capture_output=True, text=True).stdout.count("rca_gos"), 0)


class Transfer(unittest.TestCase):
    def mk(self, d):
        root = Path(d) / "src"; (root / "sub").mkdir(parents=True)
        (root / "a.txt").write_text("alpha"); (root / "sub" / "b.txt").write_text("beta")
        return root, transfer.bundle(root, ["a.txt", "sub/b.txt"], Path(d) / "x.tar.gz", "restricted", {"evaluation_id": "E"})

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            root, b = self.mk(d)
            r = transfer.verify(Path(b["archive"]), b["archive_sha256"], Path(d) / "out", Path(d) / "rc.json", "owner", "evaluator", b["manifest_sha256"])
            self.assertEqual(r["problems"], []); self.assertEqual(r["files_verified"], 2)
            self.assertEqual((Path(d) / "out" / "sub" / "b.txt").read_text(), "beta")
            with self.assertRaises(FileExistsError):                         # never overwrites
                transfer.verify(Path(b["archive"]), b["archive_sha256"], Path(d) / "out", Path(d) / "rc2.json", "o", "e")
            with self.assertRaises(FileExistsError):
                transfer.bundle(root, ["a.txt"], Path(b["archive"]), "restricted", {})

    def test_digest_mismatch_and_unsafe_and_unexpected(self):
        import tarfile, io
        with tempfile.TemporaryDirectory() as d:
            root, b = self.mk(d)
            r = transfer.verify(Path(b["archive"]), "0" * 64, Path(d) / "o1", Path(d) / "r1.json", "o", "e")
            self.assertTrue(r["problems"]); self.assertFalse((Path(d) / "o1").exists())
            evil = Path(d) / "evil.tar.gz"
            man = json.dumps({"files": [{"path": "../up.txt", "sha256": "x", "bytes": 1}]}).encode()
            with tarfile.open(evil, "w:gz") as tf:
                for name, data in (("MANIFEST.json", man), ("../up.txt", b"x")):
                    ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
            from rcascore.util import sha256_file
            r = transfer.verify(evil, sha256_file(evil), Path(d) / "o2", Path(d) / "r2.json", "o", "e")
            self.assertTrue(any("unsafe" in p for p in r["problems"])); self.assertFalse((Path(d) / "o2").exists())
            extra = Path(d) / "extra.tar.gz"
            man = json.dumps({"files": [{"path": "a.txt", "sha256": "x", "bytes": 1}]}).encode()
            with tarfile.open(extra, "w:gz") as tf:
                for name, data in (("MANIFEST.json", man), ("a.txt", b"x"), ("surprise.txt", b"y")):
                    ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
            r = transfer.verify(extra, sha256_file(extra), Path(d) / "o3", Path(d) / "r3.json", "o", "e")
            self.assertTrue(any("entry set differs" in p for p in r["problems"]))

    def test_content_mismatch_detected(self):
        import tarfile, io
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "bad.tar.gz"
            man = json.dumps({"files": [{"path": "a.txt", "sha256": "0" * 64, "bytes": 1}]}).encode()
            with tarfile.open(bad, "w:gz") as tf:
                for name, data in (("MANIFEST.json", man), ("a.txt", b"x")):
                    ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
            from rcascore.util import sha256_file
            r = transfer.verify(bad, sha256_file(bad), Path(d) / "o", Path(d) / "r.json", "o", "e")
            self.assertTrue(any("content mismatch" in p for p in r["problems"]))


class Reports(unittest.TestCase):
    def test_reports_from_synthetic_endpoints(self):
        ep = []
        for i in range(12):
            for arm, v in (("B0", 0), ("B3", 1), ("P", None if i % 4 == 0 else 0)):
                st = "judge_unscorable" if v is None else ("judged" if i % 3 else "no_assessable_prediction_known_failure")
                ep.append({"run_id": f"c{i}__{arm}", "case_id": f"c{i}", "arm": arm, "stratum": "exposed" if i < 2 else "unseen", "native_status": "completed",
                           "abstention_flag": False, "endpoint_status": st, "ordinal": v, "exact": v, "relevant": v, "override_reason": ""})
        res = {"evaluation_id": "E", "designation": "supplemental", "backbone": "b", "label": "provisional", "arm_rates_exact": analyze.arm_rates(ep, "exact"),
               "arm_rates_relevant": analyze.arm_rates(ep, "relevant"), "paired_exact": analyze.paired(ep, "exact"),
               "paired_relevant_exploratory": [dict(x, tier="exploratory_relevance") for x in analyze.paired(ep, "relevant")]}
        lock = {"judge": {"model": "m", "model_digest": "d" * 64}}
        with tempfile.TemporaryDirectory() as d:
            names = reports.write_all(Path(d), res, ep, [], {"o1": contract.aggregate([0, 2, 2, None, None])}, {"o1": "c1__B3"}, lock, None)
            self.assertIn("primary_tests.csv", names); self.assertIn("review_sample.csv", names)
            self.assertIn("supplemental", (Path(d) / "evaluation_report.md").read_text())
            rows = list(csv.DictReader(open(Path(d) / "paired_cells.csv")))
            self.assertTrue(any(r["included"] == "False" and r["exclusion_reason"] for r in rows))
            self.assertEqual(len(list(csv.DictReader(open(Path(d) / "review_sample.csv")))), 12)  # fewer than 20+4 available: all sampled, none invented
        sb = reports.side_by_side([res, dict(res, evaluation_id="E2")])
        self.assertIn("NOT pooled", sb); self.assertNotIn("pooled rate", sb)

    def test_review_sample_deterministic(self):
        u = {f"u{i}" for i in range(126)}; e = {f"e{i}" for i in range(12)}
        a = reports.review_sample(u, e); b = reports.review_sample(set(reversed(sorted(u))), e)
        self.assertEqual(a, b); self.assertEqual((sum(r["stratum"] == "unseen" for r in a), sum(r["stratum"] == "exposed" for r in a)), (20, 4))


class Review(unittest.TestCase):
    def test_kappa_and_items_blinded(self):
        self.assertAlmostEqual(reports.weighted_kappa([(0, 0), (1, 1), (2, 2), (2, 2)]), 1.0)
        self.assertIsNone(reports.weighted_kappa([(1, 1), (1, 1)]))            # no variation: undefined, not 1
        k = reports.weighted_kappa([(0, 0), (1, 1), (2, 2), (0, 2), (2, 0)])
        self.assertTrue(-1 <= k < 1)
        rows = {"E1": [{"run_id": f"c{i}__B3", "case_id": f"c{i}", "arm": "B3", "endpoint_class": "assessable", "answer": f"a{i}", "report": "r"} for i in range(4)]
                + [{"run_id": "c0__P", "case_id": "c0", "arm": "P", "endpoint_class": "no_assessable_prediction", "answer": None, "report": None}]}
        items = reports.review_items(rows, {f"c{i}": f"ref{i}" for i in range(4)}, {"c0", "c1", "c2"})
        its, key = items["E1"]
        self.assertEqual(len(its), 3)                                          # sample only, assessable only
        blob = json.dumps(its)
        for leak in ("B3", "B0", "E1", "native", "judge"):
            self.assertNotIn(leak, blob)                                       # no arm/backbone/eval/judge info in reviewer file
        self.assertEqual(its, reports.review_items(rows, {f"c{i}": f"ref{i}" for i in range(4)}, {"c0", "c1", "c2"})["E1"][0])   # deterministic


class WireFormat(unittest.TestCase):
    def test_strip_like_upstream(self):
        s, u = contract.message_texts(" A ", " B ", " C ")
        self.assertEqual(s, contract.SYSTEM_PROMPT.strip()); self.assertFalse(u.startswith("\n")); self.assertFalse(u.endswith("\n"))
        self.assertTrue(u.startswith("Group 1 (Cases 1 to 1):"))

    def test_anchor_pool_selection(self):
        pool = [{"anchor_id": f"P-{e}-{i:02d}", "prediction": f"pred{e}{i}x", "reference": f"ref{e}{i}x", "expected": e} for e in (2, 1, 0) for i in range(1, 21)]
        refs = {"c1": "ref22x", "c2": "xx pred05x yy"}                 # flags P-2-02 (reference) and P-0-05? no: pred05x text only matches expected-0 id 5
        sel, ex = calibration.select_anchors(pool, refs)
        self.assertEqual({c: sum(a["expected"] == c for a in sel) for c in (2, 1, 0)}, {2: 10, 1: 10, 0: 10})
        self.assertTrue(ex); self.assertFalse({a["anchor_id"] for a in sel} & {i for i, _ in ex})
        for c in (2, 1, 0):
            self.assertEqual(sorted({a["report_style"] for a in sel if a["expected"] == c}), sorted(calibration.STYLES))
        self.assertEqual(sel, calibration.select_anchors(pool, refs)[0])   # deterministic
        self.assertTrue(any(a["report"] == "" for a in sel)); self.assertTrue(any(len(a["report"]) > 300 for a in sel))
        sel2, _ = calibration.select_anchors(pool[:8] + pool[20:], refs)   # too few candidates -> fewer than 30, never padded
        self.assertLess(len(sel2), 30)

    def test_private_pool_file_if_present(self):
        p = Path(__file__).resolve().parents[4] / "rca_gos_scoring" / "calibration" / "anchors_v2_pool.json"
        if not p.exists():
            self.skipTest("pool not present")
        P = json.load(open(p))["pool"]
        self.assertEqual({e: sum(a["expected"] == e for a in P) for e in (2, 1, 0)}, {2: 20, 1: 20, 0: 20})
        self.assertEqual(len({a["anchor_id"] for a in P}), 60)


if __name__ == "__main__":
    unittest.main()
