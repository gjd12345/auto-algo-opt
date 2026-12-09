"""Run the zero-API CVRP SISR baseline probe and save the quality report."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Sequence

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.eval_quality_benchmark import (
    DEV_SUITE,
    add_benchmark_arguments,
    evaluate_quality_benchmark,
    write_quality_report,
)


DEFAULT_OUTPUT = REPO / "experiments" / "quality_upgrade" / "phase1_probe" / "sisr_baseline_probe.json"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    add_benchmark_arguments(parser, suites=(DEV_SUITE,), iterations=(100, 200, 500, 1000))
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    report = evaluate_quality_benchmark(
        args.suites,
        args.iters,
        seed=args.seed,
        workers=args.workers,
        use_numba=not args.no_numba,
    )
    write_quality_report(args.output, report)
    print(args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
