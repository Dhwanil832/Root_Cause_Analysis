"""Build Study B fixtures for every row of the pinned test_set.csv with SPLIT-DA-v1, and
validate the splitter against the hand-built fixtures (protocol §12.2).

Writes (under --out): DA-<id>_case.json, DA-<id>_holdings.json, manifest.json (offsets,
hashes, topics, rules), exceptions.json, validation.json. The answer column is never
written to any runtime fixture; it is not read at all.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path

from split_da_v1 import VERSION, coverage, split

H = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()
POLICY = {"reply_delay": 6, "off_topic_every": 0, "chunk_jobs": 3}      # same as the hand-built fixtures
PROFILES = [  # same neutral profiles as the hand-built fixtures (unused by the B3 GoS loop)
    {"profile_id": "infectious_inflammatory", "cues": ["fever", "infection", "inflammation", "immune"],
     "direction": "Explore infectious, inflammatory and immune explanations. Keep unobserved findings hypothetical."},
    {"profile_id": "drug_toxic_metabolic", "cues": ["drug", "treatment", "alcohol", "electrolyte"],
     "direction": "Explore medication, toxic and metabolic explanations. Keep unobserved findings hypothetical."},
    {"profile_id": "structural_neoplastic_vascular", "cues": ["mass", "tumor", "vascular", "cardiac"],
     "direction": "Explore structural, neoplastic and vascular explanations. Keep unobserved findings hypothetical."},
    {"profile_id": "other", "cues": [], "direction": "Search for plausible alternatives outside the named directions."},
]


def build(row: dict) -> tuple[dict, dict, dict, list]:
    cid = f"DA-{row['id']}"
    info, exam, tests = row["Case Information"], row["Physical Examination"], row["Diagnostic Tests"]
    docs, exceptions, mode = split(tests)
    items, holds, man_docs = [], [], []
    for n, d in enumerate(docs, 1):
        iid = f"T{n:02d}"
        text = tests[d.start:d.end]
        items.append({"item_id": iid, "text": text, "filename": f"{iid}.txt", "declared_kind": "diagnostic_test_result"})
        holds.append({"item_id": iid, "available_at": 0, "unprompted_at": 60, "topics": d.topics})
        man_docs.append({"item_id": iid, "field": "Diagnostic Tests", "start": d.start, "end": d.end,
                         "sha256": H(text), "category": d.category, "topics": d.topics, "rule": d.rule or "item"})
    presentation = f"Case information: {info}\n\nPhysical examination: {exam}"
    case = {"case_id": cid, "fixture_notice": f"DiagnosisArena case via the Graph-of-States test set; held records "
                                              f"segmented automatically by {VERSION} (verbatim slices).",
            "initial_submission_id": f"{cid}-presentation",
            "case_packet": {"incident_summary": info, "reported_claims": [
                {"claim_id": f"{cid}-PRESENTATION", "text": info, "kind": "incident_event", "source_item_ids": ["P0"]}]},
            "specialist_profiles": PROFILES,
            "initial_items": [{"item_id": "P0", "text": presentation, "filename": "P0_presentation.txt",
                               "declared_kind": "patient_presentation"}],
            "later_submissions": [{"submission_id": f"{cid}-test-results", "sender_id": "results-repository",
                                   "items": items}] if items else []}
    holdings = {"status": f"{VERSION}. Every result is available on request from the start; unrequested results "
                          "arrive late.", "documents": holds, "statements": [], "policy": POLICY}
    cov = coverage(tests, docs)
    leftover = re.sub(r"[-*\d.:\s]", "", cov["outside"])
    manifest = {"case_id": cid, "csv_id": row["id"], "mode": mode, "fields_sha256": {
        "Case Information": H(info), "Physical Examination": H(exam), "Diagnostic Tests": H(tests)},
        "documents": man_docs, "coverage": {**{k: v for k, v in cov.items() if k != "outside"},
                                            "outside_text": cov["outside"], "outside_letters": leftover}}
    return case, holdings, manifest, [{"case_id": cid, **e} for e in exceptions]


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def validate(hand_dir: Path, built: dict[str, dict]) -> dict:
    report = {}
    for path in sorted(hand_dir.glob("DA-*_case.json")):
        cid = path.name.split("_")[0]
        if cid not in built:
            continue
        hand = [i["text"] for s in json.loads(path.read_text())["later_submissions"] for i in s["items"]]
        auto = [i["text"] for s in built[cid]["later_submissions"] for i in s["items"]]
        hn, an = [_norm(t) for t in hand], [_norm(t) for t in auto]
        one_to_one = sum(1 for h in hn if h in an)
        contained = sum(1 for h in hn if any(h and h in a for a in an))
        hand_all, auto_all = "".join(hn), "".join(an)
        report[cid] = {"hand_docs": len(hand), "auto_docs": len(auto),
                       "hand_docs_identical_to_an_auto_doc": one_to_one,
                       "hand_docs_inside_one_auto_doc": contained,
                       "hand_text_chars": len(hand_all), "auto_text_chars": len(auto_all)}
    tot = {k: sum(v[k] for v in report.values()) for k in
           ("hand_docs", "auto_docs", "hand_docs_identical_to_an_auto_doc", "hand_docs_inside_one_auto_doc")}
    return {"per_case": report, "totals": tot,
            "note": "hand-built fixtures are lightly reformatted (DEV-A-001), so exact text identity is a lower "
                    "bound on boundary agreement; differences need reviewer approval"}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--csv", type=Path, required=True)
    p.add_argument("--hand", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args()
    raw = a.csv.read_bytes()
    rows = list(csv.DictReader(raw.decode("utf-8").splitlines(keepends=True)))
    a.out.mkdir(parents=True, exist_ok=True)
    built, manifest, exceptions = {}, [], []
    for row in rows:
        case, hold, man, exc = build(row)
        (a.out / f"{case['case_id']}_case.json").write_text(json.dumps(case, indent=1, ensure_ascii=False), encoding="utf-8")
        (a.out / f"{case['case_id']}_holdings.json").write_text(json.dumps(hold, indent=1, ensure_ascii=False), encoding="utf-8")
        built[case["case_id"]] = case
        manifest.append(man)
        exceptions += exc
        if not man["documents"]:
            exceptions.append({"case_id": case["case_id"], "kind": "no_held_documents"})
        if man["coverage"]["outside_letters"] and len(man["coverage"]["outside_letters"]) > 0:
            pass
    meta = {"splitter": VERSION, "csv_sha256": hashlib.sha256(raw).hexdigest(), "rows": len(rows),
            "splitter_sha256": hashlib.sha256((Path(__file__).parent / "split_da_v1.py").read_bytes()).hexdigest(),
            "builder_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    (a.out / "manifest.json").write_text(json.dumps({**meta, "cases": manifest}, indent=1, ensure_ascii=False), encoding="utf-8")
    (a.out / "exceptions.json").write_text(json.dumps(exceptions, indent=1, ensure_ascii=False), encoding="utf-8")
    val = validate(a.hand, built)
    (a.out / "validation.json").write_text(json.dumps(val, indent=1), encoding="utf-8")
    docs = [len(m["documents"]) for m in manifest]
    print(json.dumps({**meta, "docs_total": sum(docs), "docs_min": min(docs), "docs_max": max(docs),
                      "cases_zero_docs": sum(d == 0 for d in docs), "exceptions": len(exceptions),
                      "duplicated_chars": sum(m["coverage"]["in_two_plus"] for m in manifest),
                      "validation_totals": val["totals"]}, indent=1))


if __name__ == "__main__":
    main()
