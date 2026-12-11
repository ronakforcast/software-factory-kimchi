"""Optional MCP launch policy shared by the ordinary and Ferment launchers.

The policy is deliberately separate from protected factory/config.json. It only
selects an operator-owned Kimchi MCP config; it never contains server
credentials itself. A missing or disabled policy preserves the launch argv.
"""

import json
from pathlib import Path

POLICY_PATH = Path("factory") / "mcp.json"


class McpConfigError(RuntimeError):
    """The enabled MCP policy or its target cannot be used for a launch."""


def load_policy(repo):
    """Return the validated policy, or None when the policy file is absent.

    A disabled policy is intentionally not resolved: its config_path is
    irrelevant and may point at a missing file.
    """
    path = Path(repo) / POLICY_PATH
    if not path.exists():
        return None
    try:
        policy = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise McpConfigError(f"invalid MCP policy {path}: {exc}") from exc
    if not isinstance(policy, dict):
        raise McpConfigError(f"invalid MCP policy {path}: expected a JSON object")
    enabled = policy.get("enabled", False)
    config_path = policy.get("config_path")
    if not isinstance(enabled, bool):
        raise McpConfigError(f"invalid MCP policy {path}: enabled must be a boolean")
    if not enabled:
        # A disabled policy's target is irrelevant and is never read.
        return {"enabled": False, "config_path": config_path}
    if not isinstance(config_path, str) or not config_path.strip():
        raise McpConfigError(
            f"invalid MCP policy {path}: enabled requires a non-empty config_path"
        )
    return {"enabled": True, "config_path": config_path}


def resolve_config_path(repo, config_path):
    """Resolve an enabled config path against the main checkout, not a worktree."""
    target = Path(config_path).expanduser()
    if not target.is_absolute():
        target = Path(repo) / target
    return target.resolve()


def validate_config(path):
    """Require a readable JSON file without exposing its contents in errors."""
    if not path.is_file():
        raise McpConfigError(f"MCP config {path} is not a readable file")
    try:
        with path.open("r", encoding="utf-8") as handle:
            json.load(handle)
    except (OSError, UnicodeError, ValueError) as exc:
        raise McpConfigError(f"invalid MCP config {path}: {exc}") from exc


def launch_args(repo):
    """Return the literal --mcp-config argv pair for a valid enabled policy."""
    policy = load_policy(repo)
    if not policy or not policy["enabled"]:
        return []
    path = resolve_config_path(repo, policy["config_path"])
    validate_config(path)
    return ["--mcp-config", str(path)]