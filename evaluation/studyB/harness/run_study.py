"""Plan, lock-manifest and execute a study under RCA-GOS-EXP-01 v2.0.

  manifest  write frozen_manifest.json (code, prompt, harness, fixture hashes; model digest)
  plan      write run_plan.csv (seeded order; never overwritten once written)
  run       execute every planned run not yet attempted; append to attempts.csv

Each arm runs in its own process. Runs are never retried or skipped selectively: a
failed, timed-out or blocked attempt stays in the ledger with its status.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import normalize as N  # noqa: E402

HARNESS = Path(__file__).resolve().parent
PY = str(C.PROJECT / ".venv" / "bin" / "python")
ARMS = ["B0", "B1", "B2", "B3", "P"]
WALL = {"B0": 600, "B1": 600, "B2": 1200, "B3": 1200, "P": 1200}
SRC = Path(os.environ.get("RCA_EVAL_SRC", C.PROJECT / "rca_gos_eval" / "studyB-source")).resolve()
GOS_REPO, GOS_PY = SRC / "gos_repo_patched", str(SRC / "gos_venv" / "bin" / "python")
# Ollama alias of the backbone with num_ctx 32768 (the OpenAI-style endpoint ignores a per-call context)
P_MODEL = os.environ.get("RCA_P_MODEL", "gpt-oss-32k")
P_ENV = {"GOS_MODEL": P_MODEL, **({"GOS_REASONING_EFFORT": C.REASONING_EFFORT} if C.REASONING_EFFORT else {})}
SEALED = Path(os.environ.get("RCA_EVAL_SEALED", C.PROJECT / "rca_gos_eval" / "studyB-sealed")).resolve()

PLAN_SEED = 20261128
B3_FLAGS = ["--provider", "ollama_native", "--model", C.MODEL, "--num-ctx", str(C.NUM_CTX),
            "--answer-reserve", str(C.ANSWER_RESERVE),
            *(["--reasoning-effort", C.REASONING_EFFORT] if C.REASONING_EFFORT else []),
            "--max-jobs", "256", "--max-rounds", "12", "--max-job-failures", "25", "--custodian", "fixed",
            "--lead-loop", "gos", "--gos-gap", "0.3", "--gos-min-support", "2", "--gos-max-rounds", "4",
            "--max-hypotheses", "12", "--seed", str(C.SEED)]


def fixture(fixtures: Path, case_id: str) -> tuple[Path, Path]:
    return fixtures / f"{case_id}_case.json", fixtures / f"{case_id}_holdings.json"


def manifest(study: Path, fixtures: Path, cases: list[str]) -> None:
    code = {}
    for root in ("cferp", "sahs", "hera1", "ewv3", "piris", "orchestration", "scripts"):
        for f in sorted((C.V3_ROOT / root).rglob("*.py")):
            code[str(f.relative_to(C.PROJECT))] = C.sha256_file(f)
    for f in sorted((C.LEGACY_ROOT / "shared" / "llm").rglob("*.py")):
        code[str(f.relative_to(C.PROJECT))] = C.sha256_file(f)
    harness = {f.name: C.sha256_file(f) for f in sorted(HARNESS.glob("*.py"))}
    fx = {}
    for cid in cases:
        cp, hp = fixture(fixtures, cid)
        fx[cid] = {"case": str(cp), "case_sha256": C.sha256_file(cp), "holdings": str(hp),
                   "holdings_sha256": C.sha256_file(hp)}
    lock = sorted(C.PROJECT.glob("requirements*.txt"))
    C.write_json(study / "frozen_manifest.json", {
        "written": C.utc_now(), "git": C.git_head(), "environment": C.environment(),
        "backbone": {"model": C.MODEL, "temperature": C.TEMPERATURE, "seed": C.SEED, "num_ctx": C.NUM_CTX,
                     "answer_reserve": C.ANSWER_RESERVE, "reasoning_effort": C.REASONING_EFFORT,
                     "call_timeout_s": C.CALL_TIMEOUT, "client": "shared.llm OllamaChatModel + RecordingModel",
                     "schema_retries": 2, "transient_retries": 1},
        "b3_flags": B3_FLAGS, "wall_limits_s": WALL, "plan_seed": PLAN_SEED,
        "frozen_source_sha256": code, "harness_sha256": harness, "fixtures": fx,
        "dependency_files": {str(f.name): C.sha256_file(f) for f in lock},
        "task_spec_sha256": C.sha256_text(C.TASK_SPEC)})


def plan(study: Path, cases: list[str]) -> None:
    path = study / "run_plan.csv"
    if path.exists():
        raise SystemExit("run_plan.csv exists; a plan is never rewritten")
    rng = random.Random(PLAN_SEED)
    order = sorted(cases, key=lambda c: int(c.split("-")[1]) if c.split("-")[1].isdigit() else c)
    rng.shuffle(order)
    rows = []
    for cid in order:
        arms = list(ARMS)
        rng.shuffle(arms)
        for a in arms:
            rows.append({"order": len(rows) + 1, "run_id": f"{cid}__{a}__r0", "case_id": cid, "arm": a,
                         "repeat_index": 0})
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"planned {len(rows)} runs")


def _attempted(study: Path) -> set[str]:
    path = study / "attempts.csv"
    if not path.exists():
        return set()
    return {r["run_id"] for r in csv.DictReader(path.open())}


def _ledger(study: Path, row: dict) -> None:
    path = study / "attempts.csv"
    new = not path.exists()
    with path.open("a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def _unload_except(keep: str) -> None:
    """The backbone and its 32k alias are separate Ollama entries; on a small machine never keep both
    loaded. Off with RCA_UNLOAD=0 (a large server running several studies at once)."""
    if os.environ.get("RCA_UNLOAD", "1") == "0":
        return
    out = subprocess.run(["ollama", "ps"], capture_output=True, text=True).stdout.splitlines()[1:]
    for line in out:
        name = line.split()[0] if line.split() else ""
        if name and name != keep:
            subprocess.run(["ollama", "stop", name], capture_output=True)


def _seal_reference(raw_csv: Path, redacted: Path, run_id: str) -> None:
    """The paper code writes the reference diagnosis into its results CSV after the run.
    Move that file to the sealed store and keep a copy without the answer column."""
    SEALED.mkdir(parents=True, exist_ok=True)
    sealed = SEALED / f"{run_id}__p_results_with_reference.csv"
    raw_csv.replace(sealed)
    with sealed.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    fields = [f for f in (rows[0].keys() if rows else ["case_id", "prediction", "report"]) if f != "answer"]
    with redacted.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore", quoting=csv.QUOTE_ALL)
        w.writeheader()
        w.writerows(rows)


def run_one(study: Path, fixtures: Path, row: dict, evaluation_id: str) -> dict:
    case_path, holdings = fixture(fixtures, row["case_id"])
    run_dir = study / "runs" / row["run_id"]
    if run_dir.exists():
        raise SystemExit(f"{run_dir} exists; runs are never overwritten")
    native = run_dir / "native"
    native.mkdir(parents=True)
    raw_path = native / {"B3": "run.json", "P": "p_results.csv"}.get(row["arm"], "baseline_output.json")
    _unload_except(P_MODEL if row["arm"] == "P" else C.MODEL)
    cwd, extra_env = C.PROJECT, {}
    if row["arm"] == "P":
        raw_csv = native / "p_results_with_reference.csv"
        cmd = [GOS_PY, "-u", "main.py"]
        cwd, extra_env = GOS_REPO, {**P_ENV, "GOS_OUT_CSV": str(raw_csv), "GOS_CASE_IDS": row["case_id"].split("-", 1)[1]}
    elif row["arm"] == "B3":
        cmd = [PY, str(C.V3_ROOT / "scripts" / "run_v3_closed_loop.py"), "--case", str(case_path),
               "--holdings", str(holdings), "--output", str(raw_path), *B3_FLAGS]
    else:
        cmd = [PY, str(HARNESS / "arm_cli.py"), "--arm", row["arm"], "--case", str(case_path),
               "--holdings", str(holdings), "--output", str(raw_path)]
    (run_dir / "command.txt").write_text(" ".join(f"{k}={v}" for k, v in extra_env.items()) + (" " if extra_env else "")
                                         + " ".join(cmd) + f"\n# cwd: {cwd}\n", encoding="utf-8")
    env = {**os.environ, "PYTHONHASHSEED": "0", **extra_env}
    started, t0, status = C.utc_now(), time.monotonic(), None
    with (run_dir / "stdout.log").open("w") as out, (run_dir / "stderr.log").open("w") as err:
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=out, stderr=err, env=env, start_new_session=True)
        try:
            code = proc.wait(timeout=WALL[row["arm"]])
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            time.sleep(5)
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
            code, status = proc.wait(), "time_limit"
    elapsed = round(time.monotonic() - t0, 1)
    stamp = {"evaluation_id": evaluation_id, "run_id": row["run_id"], "case_id": row["case_id"],
             "arm": row["arm"], "repeat_index": int(row["repeat_index"])}
    norm_status = "normalized"
    if row["arm"] == "P" and raw_csv.exists():
        _seal_reference(raw_csv, raw_path, row["run_id"])
    if raw_path.exists():
        raw = json.loads(raw_path.read_text(encoding="utf-8")) if raw_path.suffix == ".json" else None
        initial = C.initial_items(C.load_case(case_path))
        if row["arm"] == "P":
            norm = N.normalize_p(raw_path, run_dir / "stdout.log", initial)
        else:
            norm = N.normalize_b3(raw, initial) if row["arm"] == "B3" else N.normalize_baseline(raw, initial)
        N.write_run_files(run_dir, norm, stamp)
        answer = norm["final"].get("answer")
        status = status or ("completed" if answer else "completed_no_answer")
        stop = norm["final"].get("operational_stop_category")
    else:
        norm_status, answer, stop = "no_raw_output", None, status or "crashed"
        status = status or "failed"
    C.write_json(run_dir / "run_manifest.json", {
        **stamp, "attempt": 1, "status": status, "exit_code": code, "started": started, "ended": C.utc_now(),
        "elapsed_s": elapsed, "wall_limit_s": WALL[row["arm"]], "command": cmd, "case": str(case_path),
        "case_sha256": C.sha256_file(case_path), "holdings": str(holdings), "holdings_sha256": C.sha256_file(holdings),
        "native_output": str(raw_path), "normalization": norm_status, "frozen_manifest": "../../frozen_manifest.json",
        "paired_runs": f"{row['case_id']}__*__r{row['repeat_index']}", "deviations": []})
    return {"order": row["order"], "run_id": row["run_id"], "case_id": row["case_id"], "arm": row["arm"],
            "repeat_index": row["repeat_index"], "attempt": 1, "status": status, "exit_code": code,
            "operational_stop": stop, "elapsed_s": elapsed, "started": started, "ended": C.utc_now()}


def run(study: Path, fixtures: Path, evaluation_id: str, max_runs: int = 0) -> None:
    done = _attempted(study)
    rows = list(csv.DictReader((study / "run_plan.csv").open()))
    started = 0
    for row in rows:
        if row["run_id"] in done:
            continue
        if (study / "runs" / row["run_id"]).exists():
            # Started earlier but the runner itself stopped before recording it (crash, kill,
            # reboot). Protocol: never rerun it silently; record the interrupted attempt and go on.
            note = {"order": row["order"], "run_id": row["run_id"], "case_id": row["case_id"], "arm": row["arm"],
                    "repeat_index": row["repeat_index"], "attempt": 1, "status": "interrupted_runner_stopped",
                    "exit_code": "", "operational_stop": "manual_or_infrastructure_interruption",
                    "elapsed_s": "", "started": "", "ended": C.utc_now()}
            _ledger(study, note)
            print(f"[{C.utc_now()}] {row['run_id']}: found without a result; recorded as interrupted", flush=True)
            continue
        if max_runs and started >= max_runs:
            print(f"stopping after {max_runs} runs (--max-runs); rerun to continue", flush=True)
            return
        started += 1
        print(f"[{C.utc_now()}] {row['order']}/{len(rows)} {row['run_id']}", flush=True)
        result = run_one(study, fixtures, row, evaluation_id)
        _ledger(study, result)
        print(f"   -> {result['status']} ({result['operational_stop']}) {result['elapsed_s']}s", flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=("manifest", "plan", "run"))
    p.add_argument("--study", type=Path, required=True)
    p.add_argument("--fixtures", type=Path, required=True)
    p.add_argument("--cases", default="")
    p.add_argument("--evaluation-id", default="")
    p.add_argument("--max-runs", type=int, default=0, help="stop after this many new runs (0 = all)")
    a = p.parse_args()
    a.study, a.fixtures = a.study.resolve(), a.fixtures.resolve()   # the P arm runs from another folder
    cases = [c for c in a.cases.split(",") if c]
    if a.command == "manifest":
        manifest(a.study, a.fixtures, cases)
    elif a.command == "plan":
        plan(a.study, cases)
    else:
        run(a.study, a.fixtures, a.evaluation_id or a.study.name, a.max_runs)
