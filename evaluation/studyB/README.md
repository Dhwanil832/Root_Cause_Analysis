# Study B runner (RCA-GOS-EXP-01 v2.0, server edition)

One command sets up, locks and runs all 690 trials (138 DiagnosisArena cases × arms B0, B1,
B2, B3 and P):

```bash
APPROVE_LOCK=yes bash evaluation/studyB/run_studyB.sh
```

It needs Ollama serving on `localhost:11434`, Python 3, git and network access for the
first run. It does, in order, skipping anything already done:

1. Checks Ollama, the GPU and disk space.
2. Pulls `gpt-oss:20b` if missing and creates the `gpt-oss-32k` alias for the P arm.
3. Creates `.venv` (clingo) and a separate environment for the paper code (pandas, PyYAML).
4. Clones the paper's code at the pinned commit and applies
   `comparisons/gos_head_to_head/gos_local.patch`, checking it matches the locked patch.
5. Takes the dataset CSV from that clone, checks its sha256, rebuilds all 276 fixture files
   with SPLIT-DA-v1 and checks every one against `splitter/splitter_lock.json`.
6. Writes the study folder, frozen manifest, seeded run plan, preflight and protocol lock.
   It stops if a hard gate is BLOCKED. The owner's approval is recorded from `APPROVE_LOCK=yes`.
7. Starts the runs with `nohup`, so they survive logging out.
8. After the last run, writes the mechanical checks, the inventory and checksums.

Rerunning the same command resumes from the next unattempted run. Useful options:
`MAX_RUNS=5` for a smoke test, `SETUP_ONLY=1` to stop after the lock, `FOREGROUND=1` to
stay attached, `STUDY=<folder>` to change the output folder.

Everything the run writes goes under `rca_gos_eval/` (git-ignored). Case text and reference
diagnoses never enter git. The paper code's reference column goes to `<study>-sealed/`.
The implementer does not score; the independent evaluator does (protocol §12.3).
