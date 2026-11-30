"""Record every model call of a run, and replay a recorded run.

``RecordingModel`` wraps the one model client that serves every role. Each
``ask`` is logged as an exchange: the task, a hash of the exact system prompt
and payload, and the reply (or the failure the client raised). The exchanges go
into the run JSON as ``model_exchanges``.

Given the exchanges of an earlier run, the wrapper answers a call from the
recording when its task and prompt hash match, and re-raises recorded failures.
Identical prompts asked more than once get their recorded replies in order.

On a call with no recording left (a *miss*, usually because a code change
altered what the model is shown):
- ``on_miss="stop"`` raises ``ReplayMiss``, naming the task, so the run ends there;
- ``on_miss="live"`` asks the real model and keeps going, still using recordings
  for later calls that match.

``ReplayMiss`` derives from ``BaseException`` on purpose: the role engines turn
any ``Exception`` into a job failure, which would hide where the replay diverged.
Only the bookkeeping is done here; nothing in a reply is read or changed.
"""
from __future__ import annotations

import copy
import json
from collections import defaultdict, deque
from hashlib import sha256
from typing import Any, Iterable

ON_MISS = ("stop", "live")


def _llm():
    """The shared model-client types, imported late like the runtime does."""
    from shared.llm.client import CallRecord, ModelFailure
    from shared.llm.ollama_client import PromptTooLarge
    return CallRecord, ModelFailure, {"ModelFailure": ModelFailure, "PromptTooLarge": PromptTooLarge}


class ReplayMiss(BaseException):
    """A replayed run asked something the recording does not hold."""


def prompt_hash(system: str, payload: Any) -> str:
    """Hash of the system prompt and payload, independent of dict key order."""
    text = json.dumps({"system": system, "payload": payload}, sort_keys=True,
                      ensure_ascii=False, default=str)
    return sha256(text.encode("utf-8")).hexdigest()


class RecordingModel:
    """Model-port wrapper that records each exchange and can replay a recording."""

    def __init__(self, inner: Any, replay: Iterable[dict] | None = None, *, on_miss: str = "stop") -> None:
        if on_miss not in ON_MISS:
            raise ValueError(f"on_miss must be one of {ON_MISS}")
        self.inner = inner
        self.on_miss = on_miss
        self.replaying = replay is not None
        self.exchanges: list[dict] = []
        self.misses: list[dict] = []
        self._recorded: dict[tuple[str, str], deque] = defaultdict(deque)
        for row in replay or ():
            self._recorded[(row["task"], row["prompt_sha256"])].append(row)

    def __getattr__(self, name: str) -> Any:
        # calls, raw_responses, model, provider, ... come from the real client.
        return getattr(self.inner, name)

    def ask(self, task: str, system: str, payload: dict) -> dict:
        CallRecord, ModelFailure, failure_types = _llm()
        digest = prompt_hash(system, payload)
        entry = {"index": len(self.exchanges), "task": task, "prompt_sha256": digest}
        queue = self._recorded.get((task, digest))
        if queue:
            recorded = queue.popleft()
            entry["source"] = "replay"
            self.exchanges.append(entry)
            if "failure" in recorded:
                entry["failure"] = dict(recorded["failure"])
                raise failure_types.get(recorded["failure"]["type"], ModelFailure)(
                    recorded["failure"]["message"])
            entry["output"] = copy.deepcopy(recorded["output"])
            calls = getattr(self.inner, "calls", None)
            if isinstance(calls, list):
                calls.append(CallRecord(task=task, model=getattr(self.inner, "model", ""),
                                        provider="replay", actual_call_performed=False,
                                        latency_seconds=0, tokens={}, output=copy.deepcopy(recorded["output"])))
            return copy.deepcopy(recorded["output"])
        if self.replaying:
            self.misses.append({"index": entry["index"], "task": task, "prompt_sha256": digest})
            if self.on_miss == "stop":
                raise ReplayMiss(f"replay has no recorded reply for call {entry['index']} ({task}); "
                                 "the prompt differs from the recorded run")
        entry["source"] = "live"
        self.exchanges.append(entry)
        try:
            output = self.inner.ask(task, system, payload)
        except ModelFailure as exc:
            entry["failure"] = {"type": type(exc).__name__, "message": str(exc)}
            raise
        entry["output"] = copy.deepcopy(output)
        return output


def load_exchanges(run_report: dict) -> list[dict]:
    """The recorded exchanges of a saved run, or an error if it has none."""
    rows = run_report.get("model_exchanges")
    if not isinstance(rows, list):
        raise ValueError("this run file has no model_exchanges; it was saved before recording existed")
    return rows
