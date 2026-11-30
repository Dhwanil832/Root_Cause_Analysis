# Head-to-head: the paper's Graph-of-States code and our loop on gpt-oss:20b

Results and discussion are in `GOS_LEAD_LOOP_RESULTS.md`, in the section "Head-to-head:
the paper's code and ours on the same model". This folder keeps what is needed to check or
repeat it. The paper's code itself is not copied here; get it from upstream.

**Not in git:** files that contain case text from the dataset or its reference diagnoses
(`paper_code_run/`, `our_loop_run/` and `judge/judge_replies.log`) are kept only on the
machine that ran them, like `pilot_medical/`, until the dataset's terms are checked. They
are listed below so a reviewer knows what exists and can ask for it.

| File | What it is |
|---|---|
| `upstream_commit.txt` | The upstream commit used ([gaorch85/Graph-of-States](https://github.com/gaorch85/Graph-of-States), MIT) |
| `gos_local.patch` | The local changes to that commit: model calls to Ollama, our 10 case ids, the CSV fix for Python 3.13, and the JSON re-ask |
| `gpt-oss-32k.Modelfile` | The Ollama alias with a 32k context (the OpenAI-style endpoint ignores a per-call context size) |
| `paper_code_run/answers.csv` | The paper code's answer and report for each of the 10 cases |
| `paper_code_run/run1_DA-529.log` | DA-529 |
| `paper_code_run/run2_crashed_after_4_cases.log` | 866, 381, 217 and 778 finished; it crashed on 879 when the parser returned an inner list from a broken reply |
| `paper_code_run/run3_discarded.log` | The last 5 cases with an early re-ask check that also re-asked the expert plan (a list by design). Discarded |
| `paper_code_run/run4_last_5_cases.log` | The last 5 cases (180, 537, 741, 848, 879), used in the results |
| `judge/judge_both.py` | Runs the official `evaluate_Medical.py` prompt, unchanged, on both systems' answers |
| `judge/judge_replies.log` | The judge's replies, 3 runs per system |
| `judge/judge_scores.json` | Scores per run and the median per case |

| `our_loop_run/answers_<model>.csv` | Our loop's answer and report for each case, per model, and whether the round cap forced it |

The full run files for our loop are in `outputs/fresh10/` (gpt-oss:20b),
`outputs/models/qwen3_14b/` and `outputs/models/mistral-small3.2_24b/`. `outputs/` is not in
git, so those exist only on the machine that ran them; the judge script reads them from there.

## Repeat it

Needs Ollama with `gpt-oss:20b`, and a separate Python environment with `pandas==2.3.3` and
`PyYAML==6.0.2` (the upstream requirements list torch, which this run does not use).

```bash
ollama create gpt-oss-32k -f comparisons/gos_head_to_head/gpt-oss-32k.Modelfile
```

```bash
git clone https://github.com/gaorch85/Graph-of-States gos_repo && git -C gos_repo checkout "$(cat comparisons/gos_head_to_head/upstream_commit.txt)" && git -C gos_repo apply ../comparisons/gos_head_to_head/gos_local.patch
```

From inside `gos_repo`, with `OUT` set to an absolute path for the answers file:

```bash
GOS_MODEL=gpt-oss-32k GOS_REASONING_EFFORT=low GOS_OUT_CSV="$OUT" GOS_CASE_IDS=529,180,217,381,537,741,778,848,866,879 python -u main.py
```

From the project root, to judge the paper code's answers and ours:

```bash
GOS_MODEL=gpt-oss-32k GOS_REASONING_EFFORT=low python comparisons/gos_head_to_head/judge/judge_both.py gos_repo "$OUT" outputs/fresh10 outputs/models/qwen3_14b outputs/models/mistral-small3.2_24b --runs 3
```
