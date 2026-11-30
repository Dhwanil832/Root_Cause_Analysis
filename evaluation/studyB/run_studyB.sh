#!/usr/bin/env bash
# Study B (RCA-GOS-EXP-01 v2.0, server edition): set up, lock and run all 690 trials.
#
#   APPROVE_LOCK=yes bash evaluation/studyB/run_studyB.sh                                  # gpt-oss:20b
#   MODEL=qwen3.8:27b THINK=none APPROVE_LOCK=yes bash evaluation/studyB/run_studyB.sh       # another backbone
#
# Before locking a new backbone, test it on two development cases (all 5 arms, no lock):
#   MODEL=qwen3.8:27b THINK=none SMOKE=1 bash evaluation/studyB/run_studyB.sh
#
# Safe to rerun: every step is skipped when already done, and the runs resume from the
# next unattempted one. The long run is started with nohup, so it survives logging out.
# Options (environment):
#   MODEL=gpt-oss:20b                  backbone for every arm; THINK=low (gpt-oss) or none (other families)
#   STUDY=rca_gos_eval/studyB-<model>  output folder (local only; never committed)
#   MAX_RUNS=0                         stop after N new runs (e.g. 5 for a smoke test)
#   SETUP_ONLY=1                       stop after the lock is written
#   FOREGROUND=1                       run in this terminal instead of nohup
set -euo pipefail

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
PKG="evaluation/studyB"
SRC="${RCA_EVAL_SRC:-rca_gos_eval/studyB-source}"
MODEL="${MODEL:-gpt-oss:20b}"
THINK="${THINK:-low}"
SLUG="$(echo "$MODEL" | tr ':/' '--')"
STUDY="${STUDY:-rca_gos_eval/studyB-$SLUG}"
[ "${SMOKE:-0}" = "1" ] && STUDY="${STUDY}-smoke"
P_ALIAS="${SLUG}-32k"
MAX_RUNS="${MAX_RUNS:-0}"
GOS_URL="https://github.com/gaorch85/Graph-of-States"
GOS_COMMIT="0f28c2e11b55f3dccf8e249b63286bd83b8edd35"
CSV_SHA="f8c187eefbc75976820fed7df0a0b0201c3f4446a3a0bc8936767eeeeaf6f24f"
PATCH_SHA="709e69b251a9e99f86d8e7b3ae4d415a32784dd43b1eae0255e11fc0441fcb7c"
EXPOSED="428 395 529 180 217 381 537 741 778 848 866 879"
export RCA_EVAL_SRC="$ROOT/$SRC" RCA_EVAL_STUDY="$ROOT/$STUDY" RCA_EVAL_SEALED="$ROOT/${STUDY}-sealed"
export RCA_MODEL="$MODEL" RCA_THINK="$THINK" RCA_P_MODEL="$P_ALIAS" RCA_UNLOAD="${RCA_UNLOAD:-0}"

say() { printf '\n== %s\n' "$*"; }
die() { printf '\nSTOPPED: %s\n' "$*"; exit 1; }
sha() { if command -v sha256sum >/dev/null; then sha256sum "$1" | cut -d' ' -f1; else shasum -a 256 "$1" | cut -d' ' -f1; fi; }

say "1/8 checks"
command -v ollama >/dev/null || die "ollama is not installed (https://ollama.com/download)"
curl -sf http://localhost:11434/api/version >/dev/null || die "ollama is not serving on localhost:11434 (start it: ollama serve)"
command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=name,memory.total,memory.used --format=csv || echo "(no nvidia-smi)"
python3 --version
df -h . | tail -1

say "2/8 model"
ollama list | awk '{print $1}' | grep -qx "$MODEL" || ollama pull "$MODEL"
if ! ollama list | awk '{print $1}' | grep -qx "$P_ALIAS:latest"; then
  mkdir -p "$SRC"; printf 'FROM %s\nPARAMETER num_ctx 32768\n' "$MODEL" > "$SRC/$P_ALIAS.Modelfile"
  ollama create "$P_ALIAS" -f "$SRC/$P_ALIAS.Modelfile"
fi
echo "backbone $MODEL (think: $THINK); paper-code alias $P_ALIAS; study folder $STUDY"
ollama list | awk -v m="$MODEL" -v a="$P_ALIAS:latest" '$1==m || $1==a' 

say "3/8 python environments"
[ -x .venv/bin/python ] || python3 -m venv .venv
.venv/bin/python -m pip install -q "clingo==5.8.2"
mkdir -p "$SRC"
[ -x "$SRC/gos_venv/bin/python" ] || python3 -m venv "$SRC/gos_venv"
"$SRC/gos_venv/bin/python" -m pip install -q "pandas==2.3.3" "PyYAML==6.0.2"

say "4/8 paper code (P arm) at the pinned commit, with the local patch"
if [ ! -d "$SRC/gos_repo_patched/.git" ]; then
  git clone -q "$GOS_URL" "$SRC/gos_repo_patched"
  git -C "$SRC/gos_repo_patched" checkout -q "$GOS_COMMIT"
  git -C "$SRC/gos_repo_patched" apply "$ROOT/comparisons/gos_head_to_head/gos_local.patch"
  echo "$GOS_COMMIT" > "$SRC/gos_repo_patched/UPSTREAM_COMMIT"
fi
[ "$(git -C "$SRC/gos_repo_patched" rev-parse HEAD)" = "$GOS_COMMIT" ] || die "paper code is not at $GOS_COMMIT"
# Compare content, not file modes (a clone keeps upstream's 100755; the locked patch was made from 100644 copies).
git -C "$SRC/gos_repo_patched" diff | sed -E 's/^(index [0-9a-f]+\.\.[0-9a-f]+) [0-7]+$/\1/' > "$SRC/.patch_check"
sed -E 's/^(index [0-9a-f]+\.\.[0-9a-f]+) [0-7]+$/\1/' comparisons/gos_head_to_head/gos_local.patch > "$SRC/.patch_locked"
[ "$(sha "$ROOT/comparisons/gos_head_to_head/gos_local.patch")" = "$PATCH_SHA" ] || die "comparisons/gos_head_to_head/gos_local.patch differs from the locked patch"
cmp -s "$SRC/.patch_check" "$SRC/.patch_locked" || die "paper-code changes do not match the locked patch"

say "5/8 dataset (pinned) and fixtures (SPLIT-DA-v1, hash-checked)"
cp "$SRC/gos_repo_patched/datasets/DiagnosisArena/test_set.csv" "$SRC/test_set.csv"
[ "$(sha "$SRC/test_set.csv")" = "$CSV_SHA" ] || die "dataset CSV does not match the locked sha256"
(cd "$PKG/splitter" && python3 build_fixtures_v1.py --csv "$ROOT/$SRC/test_set.csv" --hand "$ROOT/$SRC/no_hand_fixtures" \
   --out "$ROOT/$SRC/fixtures_v1" > /dev/null)
python3 - "$PKG/splitter/splitter_lock.json" "$SRC/fixtures_v1" "$PKG/splitter" <<'PY'
import hashlib, json, sys
from pathlib import Path
lock, fx, sp = json.load(open(sys.argv[1])), Path(sys.argv[2]), Path(sys.argv[3])
h = lambda p: hashlib.sha256(Path(p).read_bytes()).hexdigest()
assert h(sp / "split_da_v1.py") == lock["splitter_sha256"], "splitter differs from the approved lock"
assert h(sp / "build_fixtures_v1.py") == lock["builder_sha256"], "builder differs from the approved lock"
bad = [n for n, d in lock["fixtures"].items() if n.startswith("DA-") and h(fx / n) != d]
assert not bad, f"{len(bad)} fixtures differ from the approved lock, e.g. {bad[:3]}"
print(f"fixtures verified: {sum(n.startswith('DA-') for n in lock['fixtures'])} files match the approved lock")
PY

if [ "${SMOKE:-0}" = "1" ]; then
  say "SMOKE: all 5 arms on development cases DA-529 and DA-180 (no lock; not part of any study)"
  mkdir -p "$STUDY/fixtures"
  cp "$SRC"/fixtures_v1/DA-529_*.json "$SRC"/fixtures_v1/DA-180_*.json "$STUDY/fixtures/"
  .venv/bin/python "$PKG/harness/run_study.py" manifest --study "$STUDY" --fixtures "$STUDY/fixtures" --cases DA-529,DA-180
  [ -f "$STUDY/run_plan.csv" ] || .venv/bin/python "$PKG/harness/run_study.py" plan --study "$STUDY" --fixtures "$STUDY/fixtures" --cases DA-529,DA-180
  .venv/bin/python "$PKG/harness/run_study.py" run --study "$STUDY" --fixtures "$STUDY/fixtures" 2>&1 | tee -a "$STUDY/execution_log.txt"
  .venv/bin/python "$PKG/harness/finalize.py" "$STUDY" | head -5
  echo; echo "smoke summary (status, stop):"; cut -d, -f2,7,9,10 "$STUDY/attempts.csv"
  exit 0
fi

say "6/8 study folder, manifest, plan, preflight and lock"
if [ ! -f "$STUDY/protocol_lock.json" ]; then
  [ "${APPROVE_LOCK:-}" = "yes" ] || die "set APPROVE_LOCK=yes to record the owner's approval of the Study B lock and start"
  mkdir -p "$STUDY/fixtures"
  cp "$SRC"/fixtures_v1/DA-*_case.json "$SRC"/fixtures_v1/DA-*_holdings.json "$STUDY/fixtures/"
  python3 - "$STUDY" "$EXPOSED" <<'PY'
import csv, hashlib, sys
from pathlib import Path
study, exposed = Path(sys.argv[1]), set(sys.argv[2].split())
h = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
ids = sorted({p.name.split("_")[0][3:] for p in (study / "fixtures").glob("DA-*_case.json")}, key=int)
rows = [{"case_id": f"DA-{i}", "csv_id": i, "stratum": "exposed" if i in exposed else "unseen",
         "fixture_source": "SPLIT-DA-v1 automated", "case_sha256": h(study / "fixtures" / f"DA-{i}_case.json"),
         "holdings_sha256": h(study / "fixtures" / f"DA-{i}_holdings.json")} for i in ids]
with (study / "case_inventory.csv").open("w", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
print(len(rows), "cases;", sum(r["stratum"] == "unseen" for r in rows), "unseen")
PY
  CASES="$(python3 -c "import csv;print(','.join(r['case_id'] for r in csv.DictReader(open('$STUDY/case_inventory.csv'))))")"
  .venv/bin/python "$PKG/harness/run_study.py" manifest --study "$STUDY" --fixtures "$STUDY/fixtures" --cases "$CASES"
  [ -f "$STUDY/run_plan.csv" ] || .venv/bin/python "$PKG/harness/run_study.py" plan --study "$STUDY" --fixtures "$STUDY/fixtures" --cases "$CASES"
  RCA_OWNER_APPROVAL="APPROVE_LOCK=yes given by the research owner when launching $(date -u +%FT%TZ) on $(hostname)" \
    .venv/bin/python "$PKG/harness/prepare_lock_b.py"
  (cd "$STUDY" && sha protocol_lock.json && sha frozen_manifest.json && sha run_plan.csv) > "$STUDY/lock_checksums.txt"
else
  echo "lock exists: resuming $STUDY"
fi
[ "${SETUP_ONLY:-0}" = "1" ] && { say "setup done (SETUP_ONLY=1)"; exit 0; }

say "7/8 runs"
RUN_CMD=".venv/bin/python $PKG/harness/run_study.py run --study $STUDY --fixtures $STUDY/fixtures --max-runs $MAX_RUNS \
  && .venv/bin/python $PKG/harness/finalize.py $STUDY"
if [ "${FOREGROUND:-0}" = "1" ]; then
  bash -c "$RUN_CMD" 2>&1 | tee -a "$STUDY/execution_log.txt"
else
  nohup bash -c "$RUN_CMD" >> "$STUDY/execution_log.txt" 2>&1 &
  echo "started in the background (pid $!). Follow it with:"
  echo "  tail -f $STUDY/execution_log.txt"
  echo "Count finished runs with:"
  echo "  tail -n +2 $STUDY/attempts.csv | wc -l     # of 690"
fi
say "8/8 finalize runs automatically after the last trial (mechanical checks, inventory, checksums)"
