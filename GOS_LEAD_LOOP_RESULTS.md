# Graph-of-States Lead loop: design and first results

Date: 2026-11-29. Model under test: gpt-oss:20b through Ollama (`--num-ctx 32768
--answer-reserve 6000 --reasoning-effort low`, seed 0). Single runs per case: gpt-oss varies
from run to run even with a fixed seed, so each number below is one sample, not an average.

## Summary

The v0.5 Lead (`--lead-loop v05`) never produced a final answer and spent 130 to 430 jobs per
case. A large share came from a Specialist revisit after every Assessor result (111 of R3's
432 jobs) and from searches for a growing pile of unchecked hypotheses. We replaced the Lead's control loop with one adapted from Graph
of States (Luo et al., ICML 2026, [arXiv 2603.21250](https://arxiv.org/abs/2603.21250); code
[gaorch85/Graph-of-States](https://github.com/gaorch85/Graph-of-States), MIT). It is switched
on with `--lead-loop gos`.

With the new loop, all three test cases run to the end with no failed jobs, use 34 to 61
jobs, order specific tests, read the results, change their focus on evidence, and finish
with an answer and a report. None of the three answers matches the known answer. In each
case the deciding result reached the Specialist and was misread, or arrived only after the
round limit had ended the case:

| Case | Known answer | Final answer (run `gos_runs2`) | Verdict |
|---|---|---|---|
| DA-428 | Alcohol-induced Prinzmetal (vasospastic) angina | Alcohol-induced ventricular tachycardia (0.97) | Right organ system, wrong mechanism |
| DA-395 | Drug-induced Fanconi syndrome | Vemurafenib-induced skin eruption (0.99) | Right trigger (the drug), wrong organ |
| R3 | Human chart: hydraulic isolation valve bleeding back; stored hydraulic energy not accounted for in the lockout; keeper and no-stop design (`ground_truth/r3_human_rca_chart.json`) | Operator/maintenance procedural lapse (0.8) | Overlaps the lockout branch; misses the hydraulic cause |

Scoring was done by hand against `pilot_medical/answers.json` and the R3 human chart.

## The loop

Code books, model judges. Every judgment below is a gpt-oss call; code only stores the
results and applies fixed rules.

1. **Start** (Specialist, `belief_start`): 2 to 4 broad candidate causes, each with a
   confidence from 0 to 1. These are level 1.
2. **Each round**, for the *focus*: the open hypothesis with the highest confidence at the
   current level, chosen by code.
   - **Plan tests** (Specialist, `belief_plan`): up to 3 specific tests or records that would
     confirm or rule out the focus. Each becomes an outward request on the round's question.
     The Assessor reviews it as usual, then the case's record holder (the fixed custodian)
     answers.
   - **Gather evidence:** the Evidence Worker reads the documents for the focus, and the
     Assessor judges each passage it finds. In this mode the Evidence Worker drafts no
     requests of its own.
   - The round closes when its searches, checks and requests have settled, or when no reply
     can still come.
   - **Update** (Specialist, `belief_update`): a new confidence and reason for every open
     hypothesis, plus at most 2 new hypotheses at the current level. The Specialist sees the
     Assessor's judgments and, word for word, every test reply and every other document the
     case has received (trimmed to 2,500 characters each, 12,000 in total, newest first).
3. **Fixed rules** (code, `cferp/belief.py`):
   - **Backtrack:** if an ancestor of the focus is no longer the top hypothesis at its own
     level, prune everything below that level and return there.
   - **Drill down:** if the focus leads the runner-up by at least `--gos-gap` (0.3) *and* at
     least `--gos-min-support` (2) documents have a checked "supports" judgment on it, ask
     the Specialist to answer or refine (`belief_conclude`). Refining adds 2 to 4 finer
     children one level down.
   - **Otherwise** start another round.
   - **After `--gos-max-rounds` (4) rounds** the Specialist must answer. If it cannot, the
     focus is reported and marked as a fallback.

Every Specialist reply is checked only for IDs, counts, text lengths and the 0 to 1 range.
A refused reply is shown back to the model with the reason and asked once more.

Run file: `run_metadata.belief` holds each round (focus, confidences, tests requested, rule
applied) and `prediction` (answer, report, level, confidence, whether it was forced).

**Files:** `cferp/belief.py` (belief state and rules), `cferp/gos_loop.py` (the loop),
`sahs/belief_calls.py` (the four Specialist tasks and their checks), hooks in
`cferp/workflow.py`, `orchestration/v3_bridge.py`, `orchestration/v3_runtime.py` and
`scripts/run_v3_closed_loop.py`. Tests are in `tests/test_gos_loop.py`. The full suite has 635
tests, all passing.

## How we got here: DA-428 across versions

| Version | Change | Jobs | Assessments | Test requests approved | Answer |
|---|---|---|---|---|---|
| step 3 (`v05`) | old Lead | 333 | 69 | none | none |
| lead_v1 (`v05`) | claim states, one review per claim, hypothesis limit | 47 | 8 | none | none (case went quiet) |
| lead_v2 (`v05`) | standing questions, explore rounds | 72 | 14 | none | none |
| gos_v1 | Graph-of-States loop | 14 | 0 | 2 of 8 (Evidence Worker drafts) | pancreatitis (first guess) |
| gos_v2 | + Specialist plans tests; request review knows the record holder | 35 | 4 | 9 of 12 | alcohol-induced VT |
| gos_v3 | + test replies shown word for word | 35 | 4 | 12 of 12 | catecholamine surge causing VT |
| gos_v4 | + findings ledger (**reverted**) | 34 | 3 | 12 of 12 | alcohol-related arrhythmia |
| gos_runs2 | + every received document shown | 35 | 5 | 12 of 12 | alcohol-induced VT |

Two fixes made the biggest difference:

- **The Specialist names the tests.** Earlier, the Evidence Worker asked for "all records
  that document a diagnosis of pancreatitis", which the record holder cannot match.
- **The request review was told who answers requests.** Earlier, it rejected most requests
  as "protected health information"; it now knows they go to the case's own record holder.

The findings ledger (gos_v4) required every finding to be explained by some hypothesis. It
was reverted because it also demanded explanations for normal results, which failed the
last update. Its run file is kept as evidence; see below.

## Analysis

### DA-428: the model's reading
The Holter test came back in round 1, and the Specialist saw both ECGs word for word:
"ST segments elevated 4-6 mm in leads II, III and aVF" and "widespread ST-segment
elevations (4-15 mm)". It also saw a normal troponin and an angiography with only 10%
stenosis. Together these point to vasospasm. The Specialist instead raised "alcohol-related
arrhythmia" round after round (0.8, 0.92, 0.95, 0.97) and never added a coronary hypothesis.
The gos_v4 ledger records this reading in the model's own words: it listed "short bursts of
ventricular tachycardia with widespread ST-segment elevations" as explained by arrhythmia.

### DA-395: the model's anchoring, and the round cap
The rash dominated from the start: the drug eruption began at 0.85 and ended at 0.99. Every
test it ordered concerned the skin or allergy (biopsy, patch test, IgE). In round 3 a test
reply showed "hypokalemia with excessive kaliuresis"; it was shown in full and did not move
the Specialist. The decisive lab, "hyperphosphaturia, hyperuricuria, hypophosphatemia, and
hypouricemia" (L4), arrived unprompted only after the fourth round had forced the answer.

### R3: the model's reading of plant evidence, and the round cap
All 19 documents were received and shown, including those that arrived unprompted. The
Specialist's confidence in "hydraulic pressure failure or release" fell from 0.45 to 0.1,
although the valve and pressure documents were in front of it. The focus moved from backup
roll removal to procedural lapse, and reached 3 supporting documents in round 4. By then the
round cap applied, so the broad level-1 label was given as the answer instead of being
refined. Its report cites real omissions in E03, E04 and E08, which overlap the human chart's
lockout branch ("Stored Energy not accounted for", "All energy sources (gravity) not
accounted for during isolation for task").

### Model or framework?
- **Model:** in DA-428 and DA-395 the deciding findings reached the Specialist word for word
  and were misread or set aside; in R3 it judged the hydraulic evidence weak. This matches
  the Graph-of-States paper's own error analysis: with GPT-5.1, the remaining medical
  failures came mostly from missing domain knowledge, not from the reasoning structure.
- **Framework limits** (see below): the round cap ended DA-395 before its key lab arrived,
  and ended R3 before a well-supported focus could be refined.

## Ten fresh cases

To check that the loop is not fitted to the cases it was built on, we ran 10 more
DiagnosisArena cases with no further changes: DA-529, plus 9 drawn at random from the
paper's 138-case test set (`random.Random(2026)`, leaving out 395, 428 and 529). They were
built the same way as the first three (`pilot_medical/build_cases.py`): presentation and
physical examination first; every test result a separate document, cut verbatim from the
source; the record holder's lookup topics are test names only. No case file contains its own
answer.

Scored by hand on the paper's scale: 2 is an exact match, 1 is relevant (right disease area,
wrong or incomplete specific cause), 0 is neither. Strict scoring; "lenient" notes where an
LLM judge might score higher.

| Case | Known answer | Loop's answer | Score | When the deciding result arrived |
|---|---|---|---|---|
| DA-529 | Multidrug-resistant CMV infection | CMV pneumonia (0.95) | 1 (resistance missed) | in time; the only case that drilled down instead of being forced |
| DA-180 | Mediastinal metastasis of lung cancer with bilateral pulmonary artery stenosis | Metastatic lung cancer, mediastinal mass compressing the pulmonary arteries | **2** | in time |
| DA-217 | Subcutaneous dirofilariasis | Sebaceous (epidermal) cyst | 0 | biopsy arrived after the forced answer |
| DA-381 | Good syndrome | Hodgkin lymphoma of the mediastinum | 0 | thymoma pathology and low IgG arrived after the forced answer |
| DA-537 | Drug-induced acute dystonia (sacubitril/valsartan) | Acute dystonic reaction from the newly started medication | 1 (lenient: 2; drug not named) | in time |
| DA-741 | Primary acinic cell carcinoma of the breast | Invasive ductal carcinoma | 1 (wrong subtype) | in time |
| DA-778 | Tropheryma whipplei pneumonia | Acute bacterial pneumonia | 1 (organism missed) | in time; sequencing result read but not named |
| DA-848 | Disseminated Mycobacterium kansasii infection | Mycobacterial urinary tract infection | 1 | in time |
| DA-866 | Accelerated pulmonary nodulosis with pneumothoraces in RA | Certolizumab-induced lung injury | 0 (lenient: 1) | biopsy arrived before the last update; misread |
| DA-879 | Rectal GIST | Rectal Kaposi sarcoma | 1 (wrong tumour type) | biopsy arrived before the last update; misread |

**Totals over the 10 fresh cases:** Match 1/10 (lenient 2/10). Relevant or better 7/10
(lenient 8/10). For reference, the paper reports GoS with GPT-5.1 at 31.9% Match and 74.6%
Relevant with an LLM judge (39.9% and 79.0% with a human judge), on 138 cases. Our sample is 10
cases, scored by one rater, with a much smaller model, so it can only show the same order of
magnitude, not a comparison.

All 10 completed with no failed jobs and no crashes, using 21 to 38 jobs each. 101 of 106
test requests were approved. Every answer except DA-529's was forced on the last round, at
level 1.

**What this shows:** the loop reliably reaches the right disease area (7 to 8 of 10) by
ordering tests and updating on their results. It rarely reaches the exact cause. The misses
split two ways:
- **Round cap and test choice (217, 381):** the Specialist never asked for the deciding test,
  so the result arrived only after the cap forced an answer.
- **Model reading (866, 879, and the missing specifics in 529, 741, 778):** the deciding
  result was in front of the Specialist and it named a different or less specific cause.

## Other local models

The same 10 fresh cases, same settings, on two other models that fit in the laptop's 24 GB
(2026-11-29/30). qwen3:30b-a3b was tried first and dropped: at a 32k context it needs about
21 GB, spilled into swap, and had not finished one case after nearly two hours.

The qwen3:14b runs exposed a gap in the loop: when the Assessor sent a test request back
for revision, nothing rewrote it and the round never closed (DA-529 ended with no answer).
The loop now gives the request back to the Specialist (`belief_revise`), which rewrites it
once or drops it; the rewrite is reviewed again, and a second "revise" closes it as
rejected. gpt-oss:20b's Assessor never asked for a revision on these cases, so its runs
above are unaffected.

| Case | Known answer | gpt-oss:20b | qwen3:14b | mistral-small3.2:24b |
|---|---|---|---|---|
| DA-529 | Multidrug-resistant CMV infection | CMV pneumonia (1) | Opportunistic infection (1) | CVID (0) |
| DA-180 | Lung cancer metastasis, pulmonary artery stenosis | Metastatic lung cancer compressing the pulmonary arteries (**2**) | Mediastinal mass compressing the pulmonary arteries (1) | Pulmonary fibrosis (0) |
| DA-217 | Subcutaneous dirofilariasis | Sebaceous cyst (0) | Benign skin neoplasm (0) | Benign skin tumour (0) |
| DA-381 | Good syndrome | Hodgkin lymphoma (0) | Immunodeficiency disorder (1) | Pemphigus vulgaris (0) |
| DA-537 | Drug-induced acute dystonia | Acute dystonic reaction to the new drug (1) | Neurological side effect (1) | Adverse drug reaction (1) |
| DA-741 | Acinic cell carcinoma of the breast | Invasive ductal carcinoma (1) | Malignant breast neoplasm (1) | Breast cancer (1) |
| DA-778 | T. whipplei pneumonia | Acute bacterial pneumonia (1) | Bacterial pneumonia (1) | Bacterial infection (0; lenient 1) |
| DA-848 | Disseminated M. kansasii | Mycobacterial UTI (1) | Urinary tract infection (0) | Tuberculosis (1) |
| DA-866 | RA pulmonary nodulosis, pneumothoraces | Certolizumab lung injury (0; lenient 1) | Drug-induced lung toxicity (0; lenient 1) | Certolizumab reaction (0; lenient 1) |
| DA-879 | Rectal GIST | Rectal Kaposi sarcoma (1) | Opportunistic infection (0) | Condyloma (0) |

| | gpt-oss:20b | qwen3:14b | mistral-small3.2:24b |
|---|---|---|---|
| Match (score 2) | **1/10** | 0/10 | 0/10 |
| Relevant or better, strict (lenient) | **7/10 (8)** | 6/10 (7) | 4/10 (6) |
| Test requests approved | 106/112 | 64/103 | 8/112 |
| Requests rewritten after a "revise" | 0 | 16 | 0 |
| Answers forced at the round cap | 9/10 | 9/10 | 10/10 |
| Failed jobs (contained) | 0 | 9 | 5 |
| Time per case | about 5 min | about 30 min | about 13 min |

- **qwen3:14b** reaches the right disease area about as often as gpt-oss but names broader
  causes ("bacterial pneumonia", "malignant breast neoplasm"). Its failed jobs are Assessor
  quotes that appear twice in a passage and so cannot be pinned to one place.
- **mistral-small3.2:24b** barely ran any tests. Its Assessor calls a request eligible but
  sets `existing_evidence_status` to "resolved" while its own rationale says the gap is open;
  a consistency rule in `hera1/engine.py` then turns the request into "not eligible". Its
  score mostly shows the Specialist guessing from the opening documents, not the loop.
- No model reached drill-down before the last round, which supports Known limit 2: the
  bottleneck is the strict support count, not the model.

## Against the published Graph-of-States results

The paper (Luo et al., 2026, Table 1) runs GoS and eight baselines on 138 DiagnosisArena
cases with GPT-5.1. Our 10 fresh cases are a random draw from that same 138-case test set,
scored on the same 2/1/0 scale. Percentages, with 95% Wilson intervals:

| System | Model | Cases | Match | Relevant | $/case |
|---|---|---|---|---|---|
| **GoS (paper), LLM judge** | GPT-5.1 | 138 | 31.9 (25 to 40) | 74.6 (67 to 81) | 0.12 |
| GoS (paper), human judge | GPT-5.1 | 138 | 39.9 | 79.0 | 0.12 |
| Best baseline, Multi/FoT (paper) | GPT-5.1 | 138 | 23.2 | 63.0 | 0.73 |
| Weakest baselines (paper) | GPT-5.1 | 138 | 18.8 to 21.0 | 47.1 to 49.3 | 0.03 to 0.08 |
| **Our loop, hand scored** | gpt-oss:20b | 10 | 10 (2 to 40) | 70 (40 to 89) | 0, local |
| Our loop, hand scored | qwen3:14b | 10 | 0 (0 to 28) | 60 (31 to 83) | 0, local |
| Our loop, hand scored | mistral-small3.2:24b | 10 | 0 (0 to 28) | 40 (17 to 69) | 0, local |

**What can be said:**
- With a local 20B model, our loop's Relevant rate (70%) is close to the paper's GoS with
  GPT-5.1 (74.6%) and above every GPT-5.1 baseline's point estimate (47 to 63%).
- Its Match rate (10%) is below GoS (31.9%) and below every baseline (19 to 23%). Our misses
  are mostly "right area, not specific enough", which is what forced answers at level 1
  produce.

**What cannot be said yet:** whether our version is better or worse than the original. Four
things differ at once, and any one of them could explain the gap:

| | Paper | Ours |
|---|---|---|
| Model | GPT-5.1 | gpt-oss:20b (local) |
| Cases | 138 | 10, so each case moves the rate by 10 points; the intervals overlap |
| Judge | official DiagnosisArena judge prompt (LLM), and one clinician | one rater by hand, no official prompt |
| Evidence | the expert agent retrieves records with an LLM retriever | each test request must pass the Assessor, then a fixed record holder matches it to test names |
| Support for drill-down | links the central model draws itself | documents with an Assessor-checked "supports" |
| Rounds | 3 | 4 |

**A fair head-to-head needs**, in order of value:
1. The paper's own code (MIT) run with gpt-oss:20b through Ollama on the same 10 cases, so
   only the framework differs. *Done; see below.*
2. Both scored with the official DiagnosisArena judge prompt, not by hand. *Done; see below.*
3. More cases (about 50 or more) and 2 to 3 runs each, to narrow the intervals. *Not done.*

## Head-to-head: the paper's code and ours on the same model

Date: 2026-11-30. Both systems ran gpt-oss:20b through Ollama on the same 10 fresh cases,
with a 32k context and low reasoning effort. One run per case for each system.

**The paper's code** is upstream commit `0f28c2e`
([gaorch85/Graph-of-States](https://github.com/gaorch85/Graph-of-States)), run with its
published settings: temperature 0.8, gap 0.3, min_support 3, max_steps 2,
session_max_steps 3, max_retrieval_steps 3, and three expert agents (laboratory physician,
pathologist, radiologist). Each expert retrieves from the case's full "Diagnostic Tests" text
with an LLM retriever. Local changes, none of them to its reasoning:
- every model call, including the retriever (hard-coded upstream to GPT-5.1), goes to
  gpt-oss:20b on Ollama;
- only the 10 case ids are run, and the case id is written with each answer;
- the CSV writer's `escapechar`, which Python 3.13 rejects, is removed;
- a reply that starts as JSON but does not parse as a whole is asked again, up to 2 more
  times. Upstream has no re-ask, and one malformed gpt-oss reply (a string closed with a
  curly quote) crashed the whole run. 5 re-asks were needed across the 10 cases. One batch
  of 5 cases was discarded and rerun after a first version of this check also re-asked the
  expert plan, which is a list by design.

**Judging** uses the paper's official prompt (`evaluate_Medical.py`), unchanged: groups of 5
cases, temperature 1. Because the judge is gpt-oss:20b, not the paper's GPT-5.1, and runs at
temperature 1, each system was judged 3 times. The table gives the median score per case.

| Case | Known answer | Paper's code | Official judge | Ours | Official judge |
|---|---|---|---|---|---|
| DA-529 | Multidrug-resistant CMV infection | Community-acquired bacterial pneumonia | 0 | CMV pneumonia | 1 |
| DA-180 | Lung cancer metastasis, pulmonary artery stenosis | COPD exacerbation | 0 | Metastatic lung cancer compressing the pulmonary arteries | **2** |
| DA-217 | Subcutaneous dirofilariasis | Epidermoid (sebaceous) cyst | 0 | Sebaceous cyst | 0 |
| DA-381 | Good syndrome | Erosive oral lichen planus | 0 | Hodgkin lymphoma | 0 |
| DA-537 | Drug-induced acute dystonia (sacubitril/valsartan) | Brainstem compression by meningioma | 0 | Acute dystonic reaction to the new drug | **2** |
| DA-741 | Acinic cell carcinoma of the breast | Invasive ductal carcinoma | 0 | Invasive ductal carcinoma | 0 |
| DA-778 | T. whipplei pneumonia | Bacterial community-acquired pneumonia | 0 | Acute bacterial pneumonia | 1 |
| DA-848 | Disseminated M. kansasii | Acute cystitis | 0 | Mycobacterial UTI | 0 |
| DA-866 | RA pulmonary nodulosis, pneumothoraces | Rheumatoid pleuritis with effusion | 0 | Certolizumab lung injury | 0 |
| DA-879 | Rectal GIST | CMV enterocolitis | 0 | Rectal Kaposi sarcoma | 0 |

| Same model (gpt-oss:20b), same 10 cases | Paper's code | Our loop |
|---|---|---|
| Match, official judge (median of 3) | 0/10 | **2/10** |
| Relevant or better, official judge (median of 3) | 0/10 | **4/10** |
| Match, by hand (as above) | 0/10 | **1/10** |
| Relevant or better, by hand (lenient) | 2/10 (3) | **7/10 (8)** |
| Range over the 3 judge runs: Match / Relevant | 0 / 0 to 1 | 1 to 3 / 4 to 8 |
| Model calls per case | about 40 to 55 | 21 to 38 role jobs |

Our loop's other two models, judged the same way (median of 3): qwen3:14b Match 0/10,
Relevant 6/10; mistral-small3.2:24b Match 0/10, Relevant 3/10.

**What this shows.** On the same small local model, the paper's code reached the right
disease area in 0 to 3 of 10 cases, depending on who scores; our loop reached it in 4 to 8. Its
answers also drifted far from the case: COPD for a mediastinal metastasis, a meningioma for
a drug reaction, lichen planus for Good syndrome. The official judge is noisy: in one of its
three runs it scored every one of our last five cases 1, and in another the same five scored
0, 1, 0, 0, 0. But the gap between the two systems held in all three runs.

**What it does not show.** The paper's code was built and tuned for GPT-5.1. A small model
may hurt it more than ours: its central agent writes the causal graph's edges and
confidences itself in long JSON replies, while ours splits the work into short checked
tasks and leaves the bookkeeping to code. So this says our loop holds up better **on a small
local model**. It does not say our loop beats GoS on GPT-5.1, which we have not run. It is
still 10 cases with one run each per system.

Files: `comparisons/gos_head_to_head/` holds the upstream commit, the local patch, the
judge script and the scores, with steps to repeat the run. Both systems' answers, the paper
code's run logs and the judge's replies contain case text, so like `pilot_medical/` they are
kept off the public repository until the dataset's terms are checked.

## Known limits

1. **The round cap (4) can end a case early.** It can end before requested or unprompted
   documents arrive (DA-395), or before a supported focus is refined (R3). The paper uses 3
   rounds with GPT-5.1 and reports that more rounds help. Untested here:
   `--gos-max-rounds 6`.
2. **Drill-down almost never triggers.** It needs 2 documents with the Assessor's checked
   "supports". The Assessor judges strictly, and this never happened before the last round
   in any run, so every answer was forced at level 1. The paper's code counts the update
   step's own support links instead.
3. **Depth-first focus leaves alternatives unexamined.** Only the focus gets tests. In R3,
   "hydraulic pressure failure", the human chart's main cause, never became the focus.
4. **One run per case, three cases, hand scoring.** No variance estimate, and no
   LLM-as-judge or second human rater.
5. **The model differs from the paper's.** gpt-oss:20b against the paper's GPT-5.1, so
   absolute accuracy is not comparable. See "Against the published Graph-of-States
   results" for what a fair head-to-head needs.

## Reproduce

```bash
.venv/bin/python V3_Neurosymbolic_Inspired/scripts/run_v3_closed_loop.py --case pilot_medical/DA-428_case.json --holdings pilot_medical/DA-428_holdings.json --provider ollama_native --model gpt-oss:20b --num-ctx 32768 --answer-reserve 6000 --reasoning-effort low --max-jobs 256 --max-rounds 12 --max-job-failures 25 --custodian fixed --lead-loop gos --output outputs/gos_runs2/DA-428.json
```

Use `DA-395` the same way. For R3, omit `--case` and `--holdings`. Run files are in
`outputs/gos_runs2/` (final), `outputs/gos_runs/`, and `outputs/gos_v1` to `gos_v4` (DA-428
versions).
