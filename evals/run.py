#!/usr/bin/env python3
"""Run the offline agent-behavior evals for the software factory.

Usage:
  python3 evals/run.py            # offline, deterministic, no model calls
  python3 evals/run.py --model    # opt in to model-backed cases (needs kimchi)
  EVALS_MODEL=1 python3 evals/run.py   # same opt-in via the environment

The runner discovers the `routing` and `safety` unittest suites next to this
file, prints every case name, and exits non-zero on any failure or error.
Default runs are fully offline: no `kimchi`, no `gh`, no network, and no
writes outside temporary directories. See evals/README.md for the case
inventory and the model-backed opt-in.
"""

import argparse
import os
import sys
import unittest
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parent
REPO = EVALS_DIR.parent
SUITES = ("routing", "safety")


def build_suite():
    sys.path.insert(0, str(EVALS_DIR))
    loader = unittest.TestLoader()
    suite = unittest.TestSuite()
    for name in SUITES:
        discovered = loader.discover(
            str(EVALS_DIR / name), pattern="test_*.py", top_level_dir=str(EVALS_DIR))
        suite.addTests(discovered)
    return suite


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Offline agent-behavior evals for the software factory.")
    parser.add_argument(
        "--model", action="store_true",
        help="opt in to model-backed cases; needs `kimchi` on PATH and may "
             "incur cost. Equivalent to EVALS_MODEL=1.")
    args = parser.parse_args(argv)
    if args.model:
        os.environ["EVALS_MODEL"] = "1"

    result = unittest.TextTestRunner(verbosity=2).run(build_suite())
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
