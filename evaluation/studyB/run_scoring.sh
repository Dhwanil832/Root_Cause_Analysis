#!/usr/bin/env bash
# RCA-GOS-EVAL-01 v2.1 scoring launcher (evaluator-authored). Fails closed. No pulls, no model pulls, no investigator runs.
#   CONFIG=rca_gos_scoring/config/studyB_scoring.json bash evaluation/studyB/run_scoring.sh <mode>
# Modes (in order): preflight | calibrate | lock-draft | lock-approve | prepare | judge | analyze | status
#   judge runs BOTH executions one after the other under nohup (resumes from the immutable schedule).
set -euo pipefail
ROOT="$(git rev-parse --show-toplevel)"; cd "$ROOT"
CONFIG="${CONFIG:-rca_gos_scoring/config/studyB_scoring.json}"
[ -f "$CONFIG" ] || { echo "STOPPED: private config $CONFIG missing (run scoring/make_config.py)"; exit 1; }
MODE="${1:-}"; PY="${PY:-python3}"
cd evaluation/studyB/scoring
R() { "$PY" -m rcascore --config "$ROOT/$CONFIG" "$@"; }
echo "scoring mode=$MODE host=$(hostname) utc=$(date -u +%FT%TZ) head=$(git -C "$ROOT" rev-parse --short HEAD) tracked_changes=$(git -C "$ROOT" status --porcelain --untracked-files=no | wc -l)"
case "$MODE" in
  preflight|calibrate|lock-draft|lock-approve|analyze|status) R "$MODE" ;;
  prepare) R prepare-judging ;;
  judge)
    mkdir -p "$ROOT/rca_gos_scoring"
    for EV in $("$PY" -c "import json;print(' '.join(e['evaluation_id'] for e in json.load(open('$ROOT/$CONFIG'))['executions']))"); do
      echo "== judging $EV"; R judge --evaluation-id "$EV"
    done ;;
  *) echo "usage: run_scoring.sh preflight|calibrate|lock-draft|lock-approve|prepare|judge|analyze|status"; exit 1 ;;
esac
