"""Post-execution, READ-ONLY structural audit of SPLIT-DA-v1 against the 12 hand-built fixtures (EVAL v2.1 A3).
Computes the v2.0 §2.1 criteria that the original validation report did not give: content coverage, boundary precision/recall,
normalized test-name agreement, and custodian-resolver parity. Labelled POST-EXECUTION: it does not count as pre-lock validation
and changes nothing. Prints/writes aggregate numbers and case IDs only (no document text).
  python3 splitter_extra_checks.py --hand pilot_medical --auto rca_gos_eval/studyB-source/fixtures_v1 \
      --lock evaluation/studyB/splitter/splitter_lock.json --repo . --out rca_gos_scoring/audit/splitter_extra_checks.json
"""
import argparse, hashlib, json, re, sys
from pathlib import Path

CASES = ["DA-180", "DA-217", "DA-381", "DA-395", "DA-428", "DA-529", "DA-537", "DA-741", "DA-778", "DA-848", "DA-866", "DA-879"]


def load(dirp, cid):
    case = json.loads((Path(dirp) / f"{cid}_case.json").read_text(encoding="utf-8"))
    hold = json.loads((Path(dirp) / f"{cid}_holdings.json").read_text(encoding="utf-8"))
    text = {it["item_id"]: it["text"] for sub in case["later_submissions"] for it in sub["items"]}
    docs = [(d["item_id"], text.get(d["item_id"], ""), d["topics"]) for d in hold["documents"]]
    return docs, hold


tok = lambda t: set(re.findall(r"[a-z0-9]+", t.lower()))
num = lambda t: {x for x in tok(t) if any(c.isdigit() for c in x)}
norm = lambda t: re.sub(r"\s+", " ", t.lower()).strip()


def overlaps(a, b, thr=0.5):
    ta, tb = tok(a), tok(b)
    if not ta or not tb:
        return False
    i = len(ta & tb)
    return i / len(ta) >= thr or i / len(tb) >= thr


def main():
    ap = argparse.ArgumentParser()
    for k in ("hand", "auto", "lock", "repo", "out"):
        ap.add_argument("--" + k, required=True)
    a = ap.parse_args()
    sys.path.insert(0, str(Path(a.repo) / "V3_Neurosymbolic_Inspired"))
    from orchestration.custodian import words, MIN_SHARED
    lock = json.loads(Path(a.lock).read_text())["fixtures"]
    ident = {}
    for c in CASES:
        for suf in ("case", "holdings"):
            n = f"{c}_{suf}.json"
            ident[n] = hashlib.sha256((Path(a.auto) / n).read_bytes()).hexdigest() == lock[n]
    per, T = {}, dict(hand_docs=0, located=0, tok_cov_n=0, tok_cov_d=0, num_cov_n=0, num_cov_d=0, rev_num_n=0, rev_num_d=0,
                      hb_strict=0, hb_len=0, ab_strict=0, ab_len=0, auto_docs=0, name_exact=0, name_shared=0, name_d=0,
                      h2a_ok=0, h2a_d=0, a2h_ok=0, a2h_d=0, h2a_none=0, a2h_none=0)
    for c in CASES:
        hd, _ = load(a.hand, c)
        ad, _ = load(a.auto, c)
        atext = " ".join(t for _, t, _ in ad)
        starts, pos = [], 0
        for _, t, _ in ad:
            starts.append(pos)
            pos += len(norm(t)) + 1
        full = " ".join(norm(t) for _, t, _ in ad)
        hs = []
        for _, t, _ in hd:
            k = full.find(norm(t))
            if k >= 0:
                hs.append(k)
        T["hand_docs"] += len(hd); T["located"] += len(hs); T["auto_docs"] += len(ad)
        T["tok_cov_n"] += len(tok(" ".join(t for _, t, _ in hd)) & tok(atext)); T["tok_cov_d"] += len(tok(" ".join(t for _, t, _ in hd)))
        hn, an = num(" ".join(t for _, t, _ in hd)), num(atext)
        T["num_cov_n"] += len(hn & an); T["num_cov_d"] += len(hn)
        T["rev_num_n"] += len(an & hn); T["rev_num_d"] += len(an)
        hb = lambda s, tol: any(-3 <= s - x <= tol for x in starts)
        T["hb_strict"] += sum(1 for s in hs if hb(s, 3)); T["hb_len"] += sum(1 for s in hs if hb(s, 40))
        # auto boundaries that coincide with a hand boundary (only auto docs overlapping some located hand doc region)
        for x in starts:
            T["ab_strict"] += any(-3 <= s - x <= 3 for s in hs); T["ab_len"] += any(-3 <= s - x <= 40 for s in hs)
        # normalized test-name agreement
        for hid, ht, htop in hd:
            ov = [(aid, at, atop) for aid, at, atop in ad if overlaps(ht, at)]
            T["name_d"] += 1
            hset = {frozenset(words(x)) for x in htop}
            T["name_exact"] += any(frozenset(words(y)) in hset for _, _, atop in ov for y in atop)
            T["name_shared"] += any(len(words(" ".join(htop)) & words(" ".join(atop))) >= MIN_SHARED for _, _, atop in ov)
            # parity: hand topics as the request against AUTO holdings
            req = words(" ".join(htop))
            got = [aid for aid, at, atop in ad if len(req & words(" ".join(atop))) >= MIN_SHARED]
            T["h2a_d"] += 1
            T["h2a_none"] += (not got)
            T["h2a_ok"] += any(overlaps(ht, at) for aid, at, _ in ad if aid in got)
        for aid, at, atop in ad:
            req = words(" ".join(atop))
            got = [hid for hid, ht, htop in hd if len(req & words(" ".join(htop))) >= MIN_SHARED]
            T["a2h_d"] += 1
            T["a2h_none"] += (not got)
            T["a2h_ok"] += any(overlaps(at, ht) for hid, ht, _ in hd if hid in got)
        per[c] = {"hand_docs": len(hd), "auto_docs": len(ad), "hand_docs_located_verbatim": len(hs)}
    r = lambda n, d: round(n / d, 4) if d else None
    out = {"label": "POST-EXECUTION structural audit; not pre-lock validation; fixtures unchanged", "cases": CASES,
           "auto_fixture_hashes_match_splitter_lock": all(ident.values()), "files_checked": len(ident),
           "counts": T, "metrics": {
               "token_coverage_hand_in_auto": r(T["tok_cov_n"], T["tok_cov_d"]),
               "numeric_token_coverage_hand_in_auto (clinical-content-loss proxy)": r(T["num_cov_n"], T["num_cov_d"]),
               "numeric_token_coverage_auto_in_hand": r(T["rev_num_n"], T["rev_num_d"]),
               "hand_docs_located_verbatim": f"{T['located']}/{T['hand_docs']}",
               "boundary_recall_strict(+-3 chars)": r(T["hb_strict"], T["located"]),
               "boundary_recall_lenient(hand start within 40 chars after an auto start, i.e. heading prefix)": r(T["hb_len"], T["located"]),
               "boundary_precision_strict": r(T["ab_strict"], T["auto_docs"]), "boundary_precision_lenient": r(T["ab_len"], T["auto_docs"]),
               "auto_docs_per_hand_doc": r(T["auto_docs"], T["hand_docs"]),
               "test_name_agreement_exact_normalized": r(T["name_exact"], T["name_d"]),
               "test_name_agreement_shared>=2_words(custodian rule)": r(T["name_shared"], T["name_d"]),
               "custodian_parity_hand_topics_to_auto_holdings_retrieves_overlapping_doc": r(T["h2a_ok"], T["h2a_d"]),
               "custodian_hand_topics_no_match_in_auto": r(T["h2a_none"], T["h2a_d"]),
               "custodian_parity_auto_topics_to_hand_holdings_retrieves_overlapping_doc": r(T["a2h_ok"], T["a2h_d"]),
               "custodian_auto_topics_no_match_in_hand": r(T["a2h_none"], T["a2h_d"])},
           "per_case": per,
           "interpretation_notes": ["auto splits finer than the hand build and includes headings, so strict precision is low by construction",
                                    "hand docs were lightly reformatted (DEV-A-001), so verbatim location and token coverage are lower bounds",
                                    "parity uses the frozen custodian word-overlap rule (MIN_SHARED=2) with topics as the request text; real requests are model-written"]}
    Path(a.out).write_text(json.dumps(out, indent=1))
    print(json.dumps({k: out[k] for k in ("auto_fixture_hashes_match_splitter_lock", "files_checked", "metrics")}, indent=1))


main()
