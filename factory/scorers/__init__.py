"""Rubric-based LLM-as-a-judge scoring of finished factory jobs.

`scoring.py` holds the pure, testable pieces shared by `factory/bin/job score`
and `factory/bin/self-improve`. The JSON files are the operator-editable
knobs: rubrics (one per judged quality) and `policy.json` (thresholds, judge
model, and bounding caps). All knobs live here because `factory/config.json`
and `factory/checks.sh` are protected paths no branch may modify.
"""
