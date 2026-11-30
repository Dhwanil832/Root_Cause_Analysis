# Review of the RCA experiment plan (handoff of 2026-11-22)

**Reviewer:** Claude Code (Mac). I worked on v0.5 between about 2026-10-28 and 2026-11-19; that work is summarized in `HANDOFF.md`, with the full logs in `.claude/transcripts/`.

**Basis:** that history and the repository as pushed. Claims about GoS are taken from the handoff. I did not re-read the GoS paper or its code.

## 1. Overall assessment

**Suitable with changes; not ready to run.**

The scoring and leakage controls are careful and mostly right. But the plan assumes three things that are not yet true.

1. **V3 has not completed a clean full R3 run.**
   - v0.5 run 1 finished with 9 job failures.
   - Run 2 crashed. A queued job ran on an out-of-date snapshot, and gpt-oss left rule modality empty, so the board had 0 causal links.
   - Run 3 was stopped.
   - The smoke test of 2026-11-22 (3 jobs, work left queued) does not change this.
2. **Several code decisions are still open, and each one changes what the model sees or what it concludes.** All of them must be settled and frozen first, or the results describe a moving target.
   - The scheduler fix.
   - Six places where code judges meaning with regexes or word lists: the Assessor overrides, claim merging, word-only search, origin detection, prompt trimming and the check on claim parts.
   - Lexical or model-based retrieval.
   - Reproducibility: a fixed seed and record/replay of model calls.
3. **The intended claim is not settled (Q1).** The headline medical metric (Match/Relevant on a final diagnosis) does not measure most of what V3 is designed for:
   - provenance;
   - never declaring an unsupported cause;
   - requesting missing evidence;
   - giving the same board in any arrival order.

   Leading with Match risks judging V3 on GoS's terms rather than its own.

## 2. Corrections to the handoff

### "The R3 example in the repository is synthetic" is only partly right

- The ground truth, `ground_truth/r3_human_rca_chart.json` (23 nodes, 8 solutions), was transcribed from a real, human-authored RCA report.
- As far as I know, only the evidence documents E01–E16 were constructed for the case; the case ID contains "synthetic". Dhwanil should confirm this.

### Privacy

- The ground-truth chart and `ground_truth/claim_node_labels_REVIEW.md` contain two real staff members' names and the source report's number, in a repository that has been public. This bears directly on Q8.
- Replace the names with pseudonyms and remove the report number before anything is published.

### R3 is a development case, not a held-out test

- All of v0.5 was tuned against R3: prompts, schema enums, Assessor rules and retrieval settings.
- `ground_truth/claim_node_labels.json` and `ground_truth/evidence_map_draft.json` were also written during development.
- R3 results can only be reported as a demonstration.

### The smoke test is not comparable with the v0.5 runs

The smoke test used a 16,384-token context; the v0.5 runs used 32,768. Choose one and freeze it.

### The custodian matches on shared words; it is not a model

- `orchestration/custodian.py` is fixed so that it does not depend on the model under test.
- But it answers a request only when the request shares at least 2 word stems with a document. That rewards methods whose requests reuse the documents' wording, which is the bias Q13 worries about.
- GoS's simulator is an LLM.
- One shared custodian for all methods is right, but its design is a major confound and must be frozen deliberately.

### Medical transfer is not "prompts only"

- Industrial assumptions are built into the schemas and validation:
  - Specialist claim kinds such as `incident_event` and `component_state`;
  - Assessor statement kinds such as `incident_observation`, and the incident-claim gates;
  - origin detection keyed on document codes;
  - prompt examples about valves and carriers.
- A medical adapter will touch schemas, so it is a framework variant. Say so up front.

### V3 deliberately does not produce one final answer

- The output contract (section 8 of the handoff, Q12) is the hardest design problem, not a detail.
- A natural mapping: a claim with status `shown` at the root of a chain counts as the answer.
- Under that rule, a conservative V3 may often answer nothing. Abstention must therefore be scored explicitly.

## 3. What must be resolved before implementation, in order

1. **The claim (Q1, Q4).** Recommended framing: *evidence-grounded, incremental abductive investigation that avoids unsupported conclusions and is invariant to arrival order.* The main evidence is then the RCA process metrics plus order invariance; the medical track tests transfer and outcome.
2. **Freeze the engine (Q17).**
   - Fix the scheduler: refresh a job when it starts, then remove the temporary snapshot filter.
   - Decide, item by item, which code judgments move to gpt-oss.
   - Decide between lexical and model-based search.
   - Add a fixed seed, run one request at a time, and record and replay model calls. They are already saved in the run JSON under `model_calls`.
   - Then show that R3 completes end to end three times with zero crashes.
3. **Both cases and their labels (Q5–Q7).**
   - Identify the second case and its provenance.
   - Establish whether it was used in development.
   - Establish whether the labels cover causal links and evidence passages or only root causes.
4. **The output contract (Q12) and the custodian design (Q13).** Both apply to every method and must exist before any baseline runs.
5. **The medical dataset (Q9).**
   - Which DiagnosisArena revision to use.
   - Which 12 cases are excluded, and why.
   - The license.
   - Contamination: the cases come from published case reports, so gpt-oss may have seen them.
6. **Compute (Q23).**
   - A full V3 R3 run allows up to 256 jobs and has taken hours locally.
   - 138 cases × 4 methods × 3 repeats is very likely infeasible.
   - Estimate the cost from a pilot before committing.

## 4. Recommended minimum experiment set

**Step 0: preconditions.** Items 2 and 4 of section 3 are done and frozen.

### RCA track

This track carries the main evidence for the claim. Report each case separately.

- **Methods:**
  - V3.
  - An interactive single agent with the same request interface and custodian.
  - GoS, adapted to the shared model and custodian.
  - An all-documents-upfront model, as a reference labelled separately.
- **Variants:** 3 fixed arrival orders × 3 repeats per case.
- **Metrics:**
  - Root-cause coverage and extra incorrect causes.
  - Unsupported assertions, always reported next to coverage.
  - Causal-link correctness where labels exist.
  - Request usefulness, against the fixed evidence map.
  - Order invariance: how far the final claim statuses agree across arrival orders.

### Medical track

This track tests transfer and outcome.

- **Adapter:** freeze it on about 20 development cases.
- **Held-out runs:** run V3, the single agent and GoS on the remaining cases. Do 1 repeat on all of them, plus 3 repeats on a fixed random subset.
- **Reporting:** Match and Relevant with raw counts, paired per case, with abstentions counted.

### Ablations and robustness

- **Ablation:** remove the Assessor.
- **Ablation:** interactive evidence acquisition vs all evidence upfront.
- **Robustness (RCA only):** remove a key document and score whether V3 stays uncertain where the cause is not identifiable.

### Budget policy

- Every method gets the same caps per case on total tokens, model calls, evidence requests and wall time.
- Log what each method actually used, and report correctness against cost.
- No method gets an unlogged extra LLM step to produce its final answer.

### Scoring

- Use the rubrics proposed in the handoff.
- **LLM judge** (`scripts/judge_claim_nodes.py`): freeze its prompt and use a model from a different family than the one under test. Validate it against two human raters on a fixed sample.
- **Claim-node labels:** re-check `claim_node_labels.json` blind, since they were labelled during development.

## 5. Essential controls vs optional extensions

### Essential

- A frozen engine.
- One custodian shared by all methods.
- One output contract.
- Equal budgets, with what each method used logged.
- Failed and budget-limited runs counted in the denominators.
- R3 labelled as development.
- Staff names anonymised.
- A single-agent baseline.
- The order-invariance test.

### Optional

- V1/V2 comparisons.
- A faithful reproduction of GoS's published setup.
- Additional models.
- The remaining ablations: Clingo off, code-controlled vs model-controlled status, lexical vs model retrieval, contradictory-evidence injection, custodian helpfulness.
- An independent industrial case set. A stronger industrial claim needs more independent cases. Public investigation reports (for example from the CSB or NTSB) could be rebuilt as document sets, with the same contamination caveat.

*No code was changed and no experiments were run for this review.*
