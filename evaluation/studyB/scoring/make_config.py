"""Generate the PRIVATE scoring config on the server. Reads the served judge digest from the local Ollama
and refuses unless it starts with the owner-reported prefix. Prints no case data."""
import argparse, json, sys, urllib.request
from pathlib import Path
ap = argparse.ArgumentParser()
ap.add_argument("--repo", required=True); ap.add_argument("--out", required=True)
ap.add_argument("--judge-model", default="gemma4:31b-it-bf16"); ap.add_argument("--digest-prefix", default="df1661a2a6aa")
ap.add_argument("--input-policy", default="prediction_plus_report", choices=["prediction_plus_report", "prediction_only"])
ap.add_argument("--workers", type=int, default=1)
ap.add_argument("--base-url", default="http://localhost:11434")
ap.add_argument("--server-record", default=None)
ap.add_argument("--parser", default="strict_v1", choices=["strict_v1", "format_tolerant_v2"])
a = ap.parse_args()
R = Path(a.repo).resolve(); ex = json.load(open(Path(__file__).with_name("config.example.json")))
tags = json.load(urllib.request.urlopen("http://localhost:11434/api/tags", timeout=30))["models"]
hit = [m for m in tags if m["name"] == a.judge_model]
if not hit: sys.exit(f"{a.judge_model} is not on this server (pull it explicitly first)")
if not hit[0]["digest"].startswith(a.digest_prefix): sys.exit(f"digest {hit[0]['digest']} does not start with the owner-reported {a.digest_prefix}")
ex.pop("_comment")
ex.update(repo_root=str(R), scoring_root=str(R / "rca_gos_scoring"), source_csv=str(R / "rca_gos_eval/studyB-source/test_set.csv"),
          upstream_judge_py=str(R / "rca_gos_eval/studyB-source/gos_repo_patched/evaluate_Medical.py"),
          upstream_clone_dir=str(R / "rca_gos_eval/studyB-source/gos_repo_patched"),
          anchors_path=str(R / "rca_gos_scoring/calibration/anchors_v2_pool.json"))
ex["judge"].update(model=a.judge_model, model_digest=hit[0]["digest"], input_policy=a.input_policy, workers=a.workers, parser=a.parser, base_url=a.base_url)
if a.server_record: ex["judge"]["server_record"] = str(Path(a.server_record).resolve())
for e in ex["executions"]: e["study_dir"] = str(R / "rca_gos_eval" / e["evaluation_id"])
Path(a.out).parent.mkdir(parents=True, exist_ok=True); Path(a.out).write_text(json.dumps(ex, indent=1))
print("config written", a.out, "judge digest", hit[0]["digest"], "input_policy", a.input_policy)
