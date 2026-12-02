"""Resume-safe judge-slot journal (EVAL v2.1 A9).

SQLite (WAL, one transaction per transition) is the source of truth; every transition is also appended
to journal.jsonl with fsync (exportable ledger). A single-writer flock refuses a competing launcher.
Raw replies/errors are written atomically BEFORE the terminal status is committed.

States: planned, in_flight, completed_valid, completed_invalid, failed, interrupted_unknown, not_started_blocked
Rules on resume (never re-call a slot whose request may have been sent):
  * completed_* / failed / interrupted_unknown / not_started_blocked are final.
  * in_flight with a raw reply file on disk -> finalize from that file (reply before status).
  * in_flight with a raw error file marked request_not_sent=true -> back to planned with that evidence.
  * in_flight otherwise -> interrupted_unknown (counted invalid, not re-called).
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from pathlib import Path

from .util import atomic_write, canon, utc_now

FINAL = {"completed_valid", "completed_invalid", "failed", "interrupted_unknown", "not_started_blocked"}


class Journal:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.raw = self.root / "raw"
        self.raw.mkdir(exist_ok=True)
        self._lockfh = open(self.root / "writer.lock", "w")
        try:
            fcntl.flock(self._lockfh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit(f"another process holds the scoring lock in {self.root}; refusing to start")
        self.db = sqlite3.connect(str(self.root / "journal.sqlite"), isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS slots(
            slot_id TEXT PRIMARY KEY, opaque_id TEXT, call_index INT, ord INT, seed INT, request_hash TEXT,
            state TEXT, label INT, parse_reason TEXT, started TEXT, ended TEXT, raw_path TEXT, raw_sha256 TEXT,
            note TEXT)""")
        self._log = open(self.root / "journal.jsonl", "a", encoding="utf-8")

    # -- ledger ------------------------------------------------------------------------------
    def _event(self, slot_id, state, **kw):
        self._log.write(canon({"t": utc_now(), "slot": slot_id, "state": state, **kw}) + "\n")
        self._log.flush()
        os.fsync(self._log.fileno())

    def load_schedule(self, slots):
        """slots: dicts slot_id, opaque_id, call_index, ord, seed, request_hash. Idempotent; never alters existing rows."""
        existing = {r[0]: r[1] for r in self.db.execute("SELECT slot_id, request_hash FROM slots")}
        self.db.execute("BEGIN")
        for s in slots:
            if s["slot_id"] in existing:
                if existing[s["slot_id"]] != s["request_hash"]:
                    self.db.execute("ROLLBACK")
                    raise SystemExit(f"schedule mismatch for {s['slot_id']}: schedule changed after first load")
                continue
            self.db.execute("INSERT INTO slots(slot_id,opaque_id,call_index,ord,seed,request_hash,state) VALUES(?,?,?,?,?,?,'planned')",
                            (s["slot_id"], s["opaque_id"], s["call_index"], s["ord"], s["seed"], s["request_hash"]))
        self.db.execute("COMMIT")

    def reconcile(self):
        """Call once at start. Returns counts of actions."""
        acts = {"finalized_from_file": 0, "requeued_unsent": 0, "interrupted_unknown": 0}
        for slot_id, raw_path in self.db.execute("SELECT slot_id, raw_path FROM slots WHERE state='in_flight'").fetchall():
            ok = self.raw / f"{slot_id}.reply.json"
            er = self.raw / f"{slot_id}.error.json"
            if ok.exists():
                self.finalize_from_reply(slot_id, ok.read_bytes(), note="recovered_on_resume")
                acts["finalized_from_file"] += 1
            elif er.exists() and json.loads(er.read_text()).get("request_not_sent") is True:
                self.db.execute("UPDATE slots SET state='planned', note='requeued: error file proves request not sent' WHERE slot_id=?", (slot_id,))
                self._event(slot_id, "planned", why="request_not_sent_evidence")
                acts["requeued_unsent"] += 1
            else:
                self.db.execute("UPDATE slots SET state='interrupted_unknown', ended=?, note='in_flight at resume; send state unknowable' WHERE slot_id=?",
                                (utc_now(), slot_id))
                self._event(slot_id, "interrupted_unknown")
                acts["interrupted_unknown"] += 1
        # planned slots that already have a reply file (reply written, status never committed)
        for (slot_id,) in self.db.execute("SELECT slot_id FROM slots WHERE state='planned'").fetchall():
            ok = self.raw / f"{slot_id}.reply.json"
            if ok.exists():
                self.finalize_from_reply(slot_id, ok.read_bytes(), note="recovered_planned_with_reply")
                acts["finalized_from_file"] += 1
        return acts

    # -- transitions ---------------------------------------------------------------------------
    def start(self, slot_id):
        cur = self.db.execute("UPDATE slots SET state='in_flight', started=? WHERE slot_id=? AND state='planned'", (utc_now(), slot_id))
        if cur.rowcount != 1:
            return False
        self._event(slot_id, "in_flight")
        return True

    def write_reply(self, slot_id, raw_bytes: bytes):
        atomic_write(self.raw / f"{slot_id}.reply.json", raw_bytes)

    def write_error(self, slot_id, err: dict):
        atomic_write(self.raw / f"{slot_id}.error.json", canon(err))

    def finalize_from_reply(self, slot_id, raw_bytes: bytes, note=""):
        from .contract import parse_reply
        from .util import sha256_bytes
        label, reason, http_ok = None, "unparseable_envelope", False
        try:
            env = json.loads(raw_bytes)
            content = (env.get("message") or {}).get("content", env.get("response", ""))
            label, reason = parse_reply(content)
            http_ok = True
        except Exception:
            pass
        state = "completed_valid" if label is not None else "completed_invalid"
        self.db.execute("UPDATE slots SET state=?, label=?, parse_reason=?, ended=?, raw_path=?, raw_sha256=?, note=? WHERE slot_id=?",
                        (state, label, reason, utc_now(), f"raw/{slot_id}.reply.json", sha256_bytes(raw_bytes), note, slot_id))
        self._event(slot_id, state, label=label, reason=reason)

    def finalize_failed(self, slot_id, reason, sent_unknown=True):
        self.db.execute("UPDATE slots SET state='failed', ended=?, parse_reason=?, raw_path=?, note=? WHERE slot_id=?",
                        (utc_now(), reason, f"raw/{slot_id}.error.json", "request may have been sent" if sent_unknown else "", slot_id))
        self._event(slot_id, "failed", reason=reason)

    def requeue_unsent(self, slot_id):
        self.db.execute("UPDATE slots SET state='planned', note='requeued: connection refused before send' WHERE slot_id=? AND state='in_flight'", (slot_id,))
        self._event(slot_id, "planned", why="connection_refused_before_send")

    def block_remaining(self, reason):
        n = self.db.execute("UPDATE slots SET state='not_started_blocked', note=? WHERE state='planned'", (reason,)).rowcount
        self._event("*", "not_started_blocked", n=n, reason=reason)
        return n

    # -- queries -------------------------------------------------------------------------------
    def next_planned(self):
        return [dict(zip(("slot_id", "opaque_id", "call_index", "seed", "request_hash"), r)) for r in
                self.db.execute("SELECT slot_id,opaque_id,call_index,seed,request_hash FROM slots WHERE state='planned' ORDER BY ord")]

    def counts(self):
        return dict(self.db.execute("SELECT state, COUNT(*) FROM slots GROUP BY state").fetchall())

    def labels_by_opaque(self):
        out = {}
        for oid, ci, st, lab in self.db.execute("SELECT opaque_id, call_index, state, label FROM slots ORDER BY opaque_id, call_index"):
            out.setdefault(oid, {})[ci] = lab if st == "completed_valid" else None
        return out

    def export_rows(self):
        cols = ["slot_id", "opaque_id", "call_index", "ord", "seed", "request_hash", "state", "label", "parse_reason",
                "started", "ended", "raw_path", "raw_sha256", "note"]
        return cols, self.db.execute("SELECT " + ",".join(cols) + " FROM slots ORDER BY ord").fetchall()

    def close(self):
        self.db.close()
        self._log.close()
        fcntl.flock(self._lockfh, fcntl.LOCK_UN)
        self._lockfh.close()
