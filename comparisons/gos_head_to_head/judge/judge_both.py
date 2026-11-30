"""Score both systems with the paper's official judge (evaluate_Medical.py), unchanged prompt
and grouping (5 cases per call), on the local model. Each system's answers are judged
separately, in the same case order, and the whole judging is repeated N times because the
paper's judge runs at temperature 1.

usage: gos_venv/bin/python judge_both.py <gos_repo> <gos_results.csv> <our_outputs_dir>... --runs 3
"""
from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

CASES = ["529", "180", "217", "381", "537", "741", "778", "848", "866", "879"]


def official_prompt(repo: Path) -> str:
    tree = ast.parse((repo / "evaluate_Medical.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "system_prompt":
            return node.value.value
    raise SystemExit("system_prompt not found in evaluate_Medical.py")


def parse_scores(reply: str) -> dict[int, int]:
    """One score per "Case N" line: the first 0, 1 or 2 after the line's last colon, or after
    its last dash when there is no colon. The judge writes "Case 6 - name: **0**",
    "Case 6 - name: score 1" or "**Case 6 – name** – 0"."""
    found = {}
    for line in reply.splitlines():
        m = re.search(r"Case\s+(\d+)\b", line)
        if not m:
            continue
        tail = line.rsplit(":", 1)[1] if ":" in line[m.end():] else re.split(r"[–-]", line[m.end():])[-1]
        score = re.findall(r"[012]", tail)
        if score:
            found[int(m.group(1))] = int(score[0])
    return found


def judge(repo: Path, rows: list[tuple[str, str, str]]) -> list[int | None]:
    """rows: (case_id, prediction + ', ' + report, answer). Mirrors evaluate_Medical.py."""
    sys.path.insert(0, str(repo))
    from utils.public_function import llm_generate_response
    system_prompt, scores = official_prompt(repo), []
    for start in range(0, len(rows), 5):
        group = rows[start:start + 5]
        end = start + len(group)
        user_prompt = f"""
Group {start // 5 + 1} (Cases {start+1} to {end}):
Here is the student’s answers for this group:
"""
        for i, (_, stu, _) in enumerate(group, 1):
            user_prompt += f"{i}. Case {start+i}: {stu}\n"
        user_prompt += """
Here is the reference diagnoses for this group:
"""
        for i, (_, _, ref) in enumerate(group, 1):
            user_prompt += f"{i}. Case {start+i}: {ref}\n"
        reply = llm_generate_response(user_prompt=user_prompt, model_path="gpt-5.1", temperature=1,
                                      system_prompt=system_prompt, max_tokens=8192)
        found = parse_scores(reply)
        scores += [found.get(start + i) for i in range(1, len(group) + 1)]
        print(reply.strip()[:600], "\n---", flush=True)
    return scores


def ours(out_dir: Path, answers: dict) -> list[tuple[str, str, str]]:
    rows = []
    for c in CASES:
        pred = json.loads((out_dir / f"DA-{c}.json").read_text())["run_metadata"]["belief"]["prediction"] or {}
        rows.append((c, f"{pred.get('answer', '')}, {pred.get('report', '')}", answers[f"DA-{c}"]["final_diagnosis"]))
    return rows


def theirs(csv_path: Path) -> list[tuple[str, str, str]]:
    import pandas as pd
    df = pd.read_csv(csv_path, dtype=str).fillna("")
    by_id = {r.case_id: r for r in df.itertuples()}
    return [(c, f"{by_id[c].prediction.strip()}, {by_id[c].report.strip()}", by_id[c].answer.strip()) for c in CASES]


def main() -> None:
    args = sys.argv[1:]
    runs = int(args[args.index("--runs") + 1]) if "--runs" in args else 3
    args = [a for i, a in enumerate(args) if a != "--runs" and (i == 0 or args[i - 1] != "--runs")]
    repo, gos_csv, *our_dirs = map(Path, args)
    answers = json.loads(Path("pilot_medical/answers.json").read_text())
    systems = {"paper_gos": theirs(gos_csv)} | {f"ours:{d.name}": ours(d, answers) for d in our_dirs}
    result = {name: [] for name in systems}
    for run in range(runs):
        for name, rows in systems.items():
            print(f"=== run {run + 1} {name}", flush=True)
            result[name].append(judge(repo, rows))
    print("RESULT_JSON " + json.dumps({"cases": CASES, "scores": result}))


if __name__ == "__main__":
    main()
