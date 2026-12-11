# Factory product priorities

The current product goal is to ship the MVP issues:

- #69–#73 and #75 form the current MVP set.
- Prefer work that unblocks or directly delivers those MVP capabilities.
- Consider user impact, urgency, and dependencies across the entire queue.
- Avoid rewarding effort or issue number alone.

This file is operator-owned ranking context. An operator edits it when the
product goal changes; it is never generated from issue text at runtime.

Run `factory/bin/job prioritize` explicitly to score the current open factory
issues against this context. Scores are advisory within each manual priority
rank; dependency holds and manual priority remain authoritative.
