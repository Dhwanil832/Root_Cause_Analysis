"""Local-only judge transport (Ollama /api/chat) and the resume-safe slot runner.

One slot = one fresh context: [system prompt, rendered user prompt]. Nothing else is sent. The request
body is hashed at schedule time and re-derived at call time; a mismatch aborts that slot.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import contract
from .util import canon, load_json, sha256_bytes


def build_body(cfg: dict, system: str, user: str, seed: int) -> dict:
    opts = {"temperature": cfg["temperature"], "num_predict": cfg["num_predict"], "num_ctx": cfg["num_ctx"]}
    if cfg.get("seed_supported", True):
        opts["seed"] = seed
    return {"model": cfg["model"], "stream": False, "keep_alive": cfg.get("keep_alive", "30m"),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}], "options": opts}


def request_hash(body: dict) -> str:
    return sha256_bytes(canon(body).encode("utf-8"))


def _local_only(url: str):
    host = url.split("//", 1)[-1].split("/", 1)[0].split(":")[0]
    if host not in ("localhost", "127.0.0.1", "::1", "[::1]"):
        raise SystemExit(f"judge provider {url} is not local; remote judges need explicit owner approval")


def check_model(cfg: dict):
    """Fail closed unless the served model's full digest equals the locked digest."""
    _local_only(cfg["base_url"])
    with urllib.request.urlopen(cfg["base_url"].rstrip("/") + "/api/tags", timeout=30) as r:
        tags = json.load(r)["models"]
    hit = [m for m in tags if m["name"] == cfg["model"] or m.get("model") == cfg["model"]]
    if not hit:
        raise SystemExit(f"judge model {cfg['model']} not available on the server")
    if hit[0]["digest"] != cfg["model_digest"]:
        raise SystemExit(f"judge digest mismatch: served {hit[0]['digest']} != locked {cfg['model_digest']}")
    return hit[0]


def call_ollama(cfg: dict, body: dict):
    """Returns ('ok', raw_bytes) | ('error', err_dict). request_not_sent only for connection-refused."""
    req = urllib.request.Request(cfg["base_url"].rstrip("/") + "/api/chat", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=cfg["timeout_s"]) as r:
            raw = r.read()
        return "ok", raw, time.monotonic() - t0
    except urllib.error.URLError as e:
        refused = isinstance(getattr(e, "reason", None), ConnectionRefusedError)
        return "error", {"kind": "urlerror", "detail": repr(e)[:300], "request_not_sent": bool(refused)}, time.monotonic() - t0
    except Exception as e:  # timeout, reset, HTTP error: send state unknowable
        return "error", {"kind": type(e).__name__, "detail": repr(e)[:300], "request_not_sent": False}, time.monotonic() - t0


def run_slots(journal, cfg: dict, inputs_dir, max_slots: int, workers: int = 1, call=call_ollama, log=print):
    inputs_dir = Path(inputs_dir)
    todo = journal.next_planned()
    if len(journal.db.execute("SELECT slot_id FROM slots").fetchall()) > max_slots:
        raise SystemExit("schedule exceeds the locked slot budget; refusing to start")
    lock = threading.Lock()
    done = {"n": 0}
    stop = threading.Event()

    def work(s):
        if stop.is_set():
            return
        inp = load_json(inputs_dir / f"{s['opaque_id']}.json")
        body = build_body(cfg, inp["system"], inp["user"], s["seed"])
        if request_hash(body) != s["request_hash"]:
            with lock:
                journal.finalize_failed(s["slot_id"], "request_hash_mismatch", sent_unknown=False)
            return
        with lock:
            if not journal.start(s["slot_id"]):
                return
        kind, payload, dt = call(cfg, body)
        with lock:
            if kind == "ok":
                journal.write_reply(s["slot_id"], payload)
                journal.finalize_from_reply(s["slot_id"], payload)
            else:
                journal.write_error(s["slot_id"], payload)
                if payload.get("request_not_sent"):
                    journal.requeue_unsent(s["slot_id"])
                    stop.set()  # global resource failure pauses the schedule
                else:
                    journal.finalize_failed(s["slot_id"], payload["kind"])
            done["n"] += 1
            if done["n"] % 25 == 0:
                log(f"progress: {done['n']} slots this session; counts {journal.counts()}")

    if workers <= 1:
        for s in todo:
            work(s)
            if stop.is_set():
                break
    else:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            list(ex.map(work, todo))
    return journal.counts()
