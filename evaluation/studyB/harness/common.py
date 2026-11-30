"""Shared pieces of the RCA-GOS-EXP-01 v2.0 harness (Study A and Study B).

Kept outside the frozen framework: nothing here changes native RCA. The baselines use
the same model client stack as the frozen B3 build (shared.llm OllamaChatModel wrapped
in RecordingModel), so the backbone settings are identical: model, temperature 0,
seed 0, num_ctx 32768, think "low", JSON-schema output, client retries.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT = Path(__file__).resolve().parents[3]
V3_ROOT = PROJECT / "V3_Neurosymbolic_Inspired"
LEGACY_ROOT = PROJECT / "V1_V2_Prompt_and_Rules" / "source" / "RCA_Version_Labeled_Codebase"
for _p in (LEGACY_ROOT, V3_ROOT):
    if str(_p) in sys.path:
        sys.path.remove(str(_p))
    sys.path.insert(0, str(_p))

# Locked backbone settings, shared by every arm (B3 receives them as CLI flags).
MODEL = os.environ.get("RCA_MODEL", "gpt-oss:20b")
NUM_CTX = 32768
ANSWER_RESERVE = 6000
# gpt-oss takes "low"/"medium"/"high"; other families: RCA_THINK=none sends no think field (model default).
REASONING_EFFORT = None if os.environ.get("RCA_THINK", "low").lower() in {"", "none"} else os.environ.get("RCA_THINK", "low")
SEED = 0
TEMPERATURE = 0.0
CALL_TIMEOUT = 300
BASE_URL = "http://localhost:11434"

# Neutral shared task specification (protocol §4): no diseases, no tests named.
TASK_SPEC = (
    "You are investigating a reported case to find the best-supported explanation for it. "
    "Examine the supplied material. Propose the candidate explanations the material warrants. "
    "Keep what was reported or observed separate from what you hypothesise. Cite the case "
    "material that bears on each candidate by its item id. State what remains unresolved. "
    "Return the best-supported explanation, or say that the material is insufficient to "
    "decide. Use only the material supplied; do not invent findings."
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str), encoding="utf-8")


def write_jsonl(path: Path, rows: list[dict[str, Any]], **stamp: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for index, row in enumerate(rows):
            fh.write(json.dumps({**stamp, "event_index": index, **row}, ensure_ascii=False, default=str) + "\n")


def git_head() -> dict[str, Any]:
    run = lambda *a: subprocess.run(["git", *a], cwd=PROJECT, capture_output=True, text=True).stdout.strip()
    return {"commit": run("rev-parse", "HEAD"), "branch": run("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty_tracked_files": [l for l in run("status", "--porcelain", "--untracked-files=no").splitlines() if l]}


def ollama_digest(model: str = MODEL) -> str | None:
    out = subprocess.run(["ollama", "list"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split()
        if parts and parts[0] == model:
            return parts[1]
    return None


def environment() -> dict[str, Any]:
    ver = subprocess.run(["ollama", "--version"], capture_output=True, text=True).stdout.strip()
    return {"python": sys.version.split()[0], "platform": platform.platform(), "machine": platform.machine(),
            "ollama": ver, "model": MODEL, "model_digest": ollama_digest(),
            "python_hash_seed": os.environ.get("PYTHONHASHSEED")}


def load_case(case_path: Path) -> dict[str, Any]:
    """Investigator-visible case material only. Never reads any answer file."""
    return json.loads(Path(case_path).read_text(encoding="utf-8"))


def initial_items(case: dict[str, Any]) -> list[dict[str, str]]:
    return [{"item_id": str(r["item_id"]), "text": str(r["text"])} for r in case.get("initial_items", [])]


def held_items(case: dict[str, Any]) -> dict[str, dict[str, str]]:
    return {str(r["item_id"]): {"item_id": str(r["item_id"]), "text": str(r["text"]),
                                "declared_kind": str(r.get("declared_kind", "case_material"))}
            for s in case.get("later_submissions", []) for r in s.get("items", [])}


def model_client(task_schemas: dict[str, Any]):
    """Same stack and settings as the frozen B3 build."""
    from shared.llm.factory import create_model_client
    from orchestration.model_recording import RecordingModel
    return RecordingModel(create_model_client(
        provider="ollama_native", model=MODEL, base_url=BASE_URL, timeout=CALL_TIMEOUT, retries=1,
        response_format="json_object", temperature=TEMPERATURE, keep_alive=None,
        task_schemas=task_schemas, schema_retries=2, num_ctx=NUM_CTX, think=REASONING_EFFORT, seed=SEED,
    ))


def client_log(client: Any) -> dict[str, Any]:
    calls = []
    for c in getattr(client, "calls", []) or []:
        calls.append({k: getattr(c, k, None) for k in
                      ("task", "model", "provider", "actual_call_performed", "latency_seconds", "tokens", "output")})
    return {"model_exchanges": client.exchanges, "model_calls": calls,
            "model_raw_responses": list(getattr(client, "raw_responses", []) or []),
            "http_attempts": getattr(client, "http_attempts", None)}


class Timer:
    def __enter__(self):
        self.t0, self.started = time.monotonic(), utc_now()
        return self

    def __exit__(self, *exc):
        self.elapsed_s, self.ended = round(time.monotonic() - self.t0, 3), utc_now()
