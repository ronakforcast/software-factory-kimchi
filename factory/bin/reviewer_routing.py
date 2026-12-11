"""Select whole-PR reviewers and explain path-based overrides.

`factory/bin/route` uses this for the pre-worktree intake route and for the
post-build `route paths` refresh. Reviewer names come from config.json's risk
`routing` and intake `surfaces`; an optional top-level `path_reviewers` map of
glob rules replaces the risk selection for matching paths in the committed PR
diff, and `models.json` overrides apply to whatever selection survives. The
module computes and explains; `factory/bin/job` owns every state write.
"""

from fnmatch import fnmatchcase

# Every reviewer the factory can spawn: the risk reviewer plus the three
# surface reviewers from config.json `surface_reviewers`.
REVIEWER_SURFACES = {"security": "security", "ui": "ui", "ux": "ui"}
REVIEWERS = {"code", *REVIEWER_SURFACES}


def path_rules(config):
    """Validate the optional `path_reviewers` map; absent and {} disable it."""
    rules = config.get("path_reviewers", {})
    if not isinstance(rules, dict):
        raise ValueError("path_reviewers must be an object mapping globs to reviewer lists")
    for pattern, names in rules.items():
        if not isinstance(pattern, str) or not pattern.strip():
            raise ValueError("path_reviewers patterns must be non-empty glob strings")
        key = f"path_reviewers[{pattern!r}]"
        if not isinstance(names, list) or not names:
            raise ValueError(f"{key} must be a non-empty array of reviewer names")
        seen = set()
        for name in names:
            if not isinstance(name, str):
                raise ValueError(f"{key} reviewer names must be strings")
            if name not in REVIEWERS:
                raise ValueError(
                    f"{key} has unknown reviewer {name!r}; use one of {', '.join(sorted(REVIEWERS))}")
            if name in seen:
                raise ValueError(f"{key} has duplicate reviewer {name!r}")
            seen.add(name)
    return rules


def matches_path(path, pattern):
    """Case-sensitive glob match against a repository-relative POSIX path.

    Patterns without `/` match the basename at any depth (`*.sql`,
    `Dockerfile*`); patterns with `/` are anchored at the repository root and
    match segment by segment, where `**` spans zero or more directories
    (`src/auth/**` covers `src/auth/login.py` and `src/auth/session/refresh.py`)
    and `*` stays inside one segment.
    """
    if "/" not in pattern:
        return fnmatchcase(path.rsplit("/", 1)[-1], pattern)
    parts = path.split("/")
    segments = pattern.split("/")
    positions = {0}
    for index, segment in enumerate(segments):
        if segment == "**":
            # A trailing /** selects descendants, not a file at the prefix itself.
            start = min(positions) + (index == len(segments) - 1)
            positions = set(range(start, len(parts) + 1))
        else:
            positions = {i + 1 for i in positions
                         if i < len(parts) and fnmatchcase(parts[i], segment)}
        if not positions:
            return False
    return len(parts) in positions


def intake_baselines(intake, config):
    """The risk map and every intake surface's required reviewer map."""
    risk = config["routing"].get(intake["risk"])
    if risk is None:
        raise ValueError(
            f"risk {intake['risk']!r} isn't in config.json routing ({', '.join(config['routing'])})")
    surfaces = {}
    for surface in intake["surfaces"]:
        extra = config["surface_reviewers"].get(surface)
        if extra is None:
            raise ValueError(
                f"surface {surface!r} isn't in config.json surface_reviewers "
                f"({', '.join(config['surface_reviewers'])})")
        surfaces[surface] = extra
    return risk, surfaces


def with_mandatory_reviewers(baselines, surfaces, policy):
    """Merge surface reviewers on top, then apply models.json overrides."""
    reviewers = dict(baselines)
    for required in surfaces.values():
        reviewers.update(required)
    return {name: policy["overrides"].get(f"reviewer-{name}", model)
            for name, model in reviewers.items()}


def reviewer_models(intake, config, policy):
    """The original risk-plus-surfaces selection, with model overrides."""
    risk, surfaces = intake_baselines(intake, config)
    return with_mandatory_reviewers(risk, surfaces, policy)


def path_agents(intake, config, policy, paths, build_round, commit):
    """Route one build round's reviewers from its committed changed paths.

    Each path starts with the risk-derived reviewers. Every rule matching the
    path contributes its list, and the deduplicated union replaces the risk
    names for that path; unmatched paths keep them. Mandatory surface
    reviewers are merged back on top and can never be removed by a rule.
    Returns the `agents` payload: the final `reviewers` model map plus the
    `routing` audit for this round and commit.
    """
    rules = path_rules(config)
    risk, surfaces = intake_baselines(intake, config)
    paths = sorted({path.strip() for path in paths if isinstance(path, str) and path.strip()})
    defaults = sorted(risk)
    chosen = set() if paths else set(defaults)
    details = {}
    reasons = []
    if not rules:
        reasons.append("No path_reviewers rules are configured; reviewers stay risk-derived.")
    if not paths:
        reasons.append("The committed diff has no changed paths; reviewers stay risk-derived.")
    matched_any = False
    for path in paths:
        matched = [pattern for pattern in sorted(rules) if matches_path(path, pattern)]
        if matched:
            matched_any = True
            names = sorted({name for pattern in matched for name in rules[pattern]})
        else:
            names = list(defaults)
        details[path] = {"matched_patterns": matched, "risk_reviewers": list(defaults),
                        "selected_reviewers": names}
        chosen.update(names)
        if matched:
            reasons.append(
                f"{path} matches {', '.join(repr(pattern) for pattern in matched)}: "
                f"replace risk reviewers ({', '.join(defaults) or 'none'}) with "
                f"{', '.join(names) or 'none'}.")
        else:
            reasons.append(f"{path} matches no path rule: retain risk reviewers "
                           f"({', '.join(defaults) or 'none'}).")
    if rules and paths and not matched_any:
        reasons.append("No configured path rule matched any changed path; "
                        "reviewers stay risk-derived.")

    baselines = {}
    for name in sorted(chosen):
        if name in risk:
            baselines[name] = risk[name]
            continue
        surface = REVIEWER_SURFACES.get(name)
        model = config["surface_reviewers"].get(surface, {}).get(name)
        if model is None:
            raise ValueError(f"no configured baseline model for reviewer {name!r}")
        baselines[name] = model
    surface_reviewers = {surface: sorted(required)
                         for surface, required in surfaces.items()}
    for surface, names in surface_reviewers.items():
        if names:
            reasons.append(f"Intake surface {surface!r} always adds {', '.join(names)} "
                           "regardless of path rules.")
    reviewers = with_mandatory_reviewers(baselines, surfaces, policy)
    return {
        "reviewers": reviewers,
        "routing": {
            "round": build_round,
            "commit": commit,
            "changed_paths": paths,
            "paths": details,
            "surface_reviewers": surface_reviewers,
            "final_reviewers": sorted(reviewers),
            "reasons": reasons,
        },
    }
