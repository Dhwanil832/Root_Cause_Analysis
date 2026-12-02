"""Official judge contract (upstream evaluate_Medical.py @ 0f28c2e) and its adapters.

Upstream facts (verified from the pinned file, sha256 7036af6c...c6afc8):
  * input per case = prediction.strip() + ", " + report.strip(); reference = answer.strip()
  * cases are judged in groups of 5 per call, temperature 1, max_tokens 8192
  * the upstream script prints the reply and has NO parser.
This module reproduces the rendered prompt for a group of ONE case (the only adaptation: each of
our calls is its own fresh group "Group 1 (Cases 1 to 1)"), and supplies the parser the protocol
requires ("retain upstream parser or documented equivalent with tests"). No salvage of malformed
replies: a reply is valid only if it contains exactly one score line for Case 1 with a label 0, 1 or 2.
"""
from __future__ import annotations

import re
from pathlib import Path

SYSTEM_PROMPT = (Path(__file__).with_name("official_system_prompt.txt")).read_text(encoding="utf-8")


def student_text(prediction: str, report: str) -> str:
    """Upstream: (df.prediction.fillna('').str.strip() + ', ' + df.report.fillna('').str.strip())."""
    return (prediction or "").strip() + ", " + (report or "").strip()


def render_user_prompt(prediction: str, report: str, reference: str, input_policy: str = "prediction_plus_report") -> str:
    """Byte-equivalent to upstream for group_size=1, group_idx=0 (checked by tests against the real file)."""
    if input_policy == "prediction_plus_report":
        stu = student_text(prediction, report)
    elif input_policy == "prediction_only":
        stu = (prediction or "").strip()
    else:
        raise ValueError(f"unknown input_policy {input_policy!r}")
    ref = (reference or "").strip()
    start, end = 0, 1
    up = f"""
Group {0 // 5 + 1} (Cases {start+1} to {end}):
Here is the student’s answers for this group:
"""
    up += f"{1}. Case {start+1}: {stu}\n"
    up += f"""
Here is the reference diagnoses for this group:
"""
    up += f"{1}. Case {start+1}: {ref}\n"
    return up


def message_texts(prediction: str, report: str, reference: str, input_policy: str = "prediction_plus_report"):
    """Exactly what upstream llm_generate_response puts on the wire: system_prompt.strip(), user_prompt.strip()."""
    return SYSTEM_PROMPT.strip(), render_user_prompt(prediction, report, reference, input_policy).strip()


_LINE = re.compile(r"^[\s>*_`#-]*(?:\d+\s*\.\s*)?\**\s*Case\s+1\b(?P<rest>[^\n]*)$", re.IGNORECASE | re.MULTILINE)
_SCORE = re.compile(r"score\s*[:=：]?\s*[\*_`\[(]*\s*(?P<v>[^\s;.,)\]*_`]+)", re.IGNORECASE)


def parse_reply(content: str):
    """Return (label, reason). label in {0,1,2} or None. Strict: exactly one score line for Case 1."""
    if not isinstance(content, str) or not content.strip():
        return None, "empty_reply"
    lines = [m for m in _LINE.finditer(content) if _SCORE.search(m.group("rest"))]
    if not lines:
        return None, "no_score_line"
    if len(lines) > 1:
        return None, "multiple_score_lines"
    sm = list(_SCORE.finditer(lines[0].group("rest")))
    if len(sm) != 1:
        return None, "multiple_scores_in_line"
    v = sm[0].group("v")
    if v in ("0", "1", "2"):
        return int(v), "ok"
    return None, "label_out_of_contract"


def aggregate(labels):
    """labels: list of 0/1/2/None for the five planned calls. Returns dict per EVAL §14.2."""
    valid = [x for x in labels if x in (0, 1, 2)]
    n = len(valid)
    out = {"valid_n": n, "invalid_n": len(labels) - n, "votes": {k: valid.count(k) for k in (0, 1, 2)}}
    if n < 3:
        out.update(median=None, scorable=False, disagreement=None, unanimous=None)
        return out
    s = sorted(valid)
    med = s[n // 2] if n % 2 == 1 else s[n // 2 - 1]  # four valid: lower middle
    out.update(median=med, scorable=True, disagreement=len(set(valid)) > 1, unanimous=len(set(valid)) == 1)
    return out


def pair_agreement(labels):
    """(agreeing valid pairs, valid pairs) over the planned calls."""
    v = [x for x in labels if x in (0, 1, 2)]
    pairs = [(a, b) for i, a in enumerate(v) for b in v[i + 1:]]
    return sum(a == b for a, b in pairs), len(pairs)
