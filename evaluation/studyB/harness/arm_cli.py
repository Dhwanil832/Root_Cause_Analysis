"""Run one baseline arm in its own process (fresh state): B0, B1 or B2."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common as C  # noqa: E402
import baselines  # noqa: E402

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--arm", choices=("B0", "B1", "B2"), required=True)
    p.add_argument("--case", type=Path, required=True)
    p.add_argument("--holdings", type=Path)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    result = baselines.run_b2(a.case, a.holdings) if a.arm == "B2" else baselines.run_single(a.arm, a.case)
    C.write_json(a.output, result)
    print(f"{a.arm} {result['case_id']} stop={result['stop_category']} errors={len(result['errors'])}")
