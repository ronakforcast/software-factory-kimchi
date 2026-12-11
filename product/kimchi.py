"""Kimchi CLI invocation and session usage extraction for the product engine."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess

# How often a running subprocess is polled for completion and cancellation.
CHECK_INTERVAL = 0.1
# Seconds to wait after SIGTERM before killing a cancelling subprocess.
TERMINATE_GRACE = 2.0
# Characters of command stderr kept in failure messages.
STDERR_TAIL = 500


class KimchiError(Exception):
    """An agent stage could not be launched as contracted."""


class ModelResolutionError(KimchiError):
    """factory/bin/route could not resolve a model for the agent."""


@dataclass
class ProcessResult:
    """Outcome of one subprocess run, including cancellation."""

    args: object
    returncode: int
    stdout: str
    stderr: str
    cancelled: bool = False


def tail(text, limit=STDERR_TAIL):
    """Return the last ``limit`` characters of text, whitespace-stripped."""
    text = (text or "").strip()
    return text[-limit:]


def usage_tokens(usage):
    """Sum Kimchi token counts with the same field fallbacks as factory/bin/job."""
    if "input_tokens" in usage:
        return (usage.get("input_tokens", 0) + usage.get("output_tokens", 0)
                + usage.get("cache_creation_input_tokens", 0) + usage.get("cache_read_input_tokens", 0))
    return (usage.get("input", 0) + usage.get("output", 0)
            + usage.get("cacheRead", 0) + usage.get("cacheWrite", 0))


def usage_cost(usage):
    """Return the direct USD cost recorded on one usage dict, or 0."""
    direct = (usage.get("cost") or {}).get("total")
    if isinstance(direct, (int, float)) and not isinstance(direct, bool) and direct > 0:
        return float(direct)
    return 0.0


def transcript_entries(path):
    """Yield (line number, object) for complete JSON lines; bad lines are ignored."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            yield number, json.loads(line)
        except ValueError:
            continue


def _assistant_usage(entry):
    """Return the usage dict of an assistant entry, or None."""
    if not isinstance(entry, dict):
        return None
    message = entry.get("message")
    is_assistant = entry.get("type") == "assistant" or (
        entry.get("type") == "message" and isinstance(message, dict) and message.get("role") == "assistant"
    )
    if not is_assistant or not isinstance(message, dict):
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict) or not usage:
        return None
    return usage


def extract_usage(sessions_dir):
    """Sum cost and tokens over every Kimchi transcript under a session directory."""
    root = Path(sessions_dir)
    tokens_total = 0
    cost = 0.0
    seen = set()
    for path in sorted(root.rglob("*.jsonl")):
        physical = path.resolve()
        if physical in seen:
            continue
        seen.add(physical)
        usage_by_message = {}
        for number, entry in transcript_entries(path):
            usage = _assistant_usage(entry)
            if usage is None:
                continue
            message = entry["message"]
            key = message.get("responseId") or message.get("id") or f"line-{number}"
            usage_by_message[key] = usage
        tokens_total += sum(usage_tokens(usage) for usage in usage_by_message.values())
        cost += sum(usage_cost(usage) for usage in usage_by_message.values())
    return {"cost_usd": cost, "tokens_total": tokens_total}


def contract_path(repo_path, agent):
    """Return the agent contract path, raising when the contract is missing."""
    path = Path(repo_path) / ".kimchi" / "agents" / f"{agent}.md"
    if not path.is_file():
        raise KimchiError(f"Agent contract not found: {path}")
    return path


def resolve_model(repo_path, agent):
    """Resolve the model id for an agent via factory/bin/route in the project repo."""
    route = Path(repo_path) / "factory" / "bin" / "route"
    try:
        result = subprocess.run([str(route), "model", agent], cwd=str(repo_path),
                                capture_output=True, text=True)
    except OSError as exc:
        raise ModelResolutionError(f"Could not run factory/bin/route for agent '{agent}': {exc}") from None
    if result.returncode != 0:
        raise ModelResolutionError(
            f"factory/bin/route model {agent} exited with {result.returncode}: {tail(result.stderr)}")
    model = result.stdout.strip()
    if not model:
        raise ModelResolutionError(f"factory/bin/route model {agent} printed no model id")
    return model


def agent_command(task, *, model, sessions_dir, contract_path):
    """Build the exact headless Kimchi argv for one agent stage."""
    return [
        "kimchi", "-p", task,
        "--model", model,
        "--session-dir", str(sessions_dir),
        "--append-system-prompt", str(contract_path),
        "--approve",
    ]


def build_task(request, stage_id, prior_artifacts, artifacts_dir):
    """Compose the agent task prompt: request, acceptance, prior artifacts, output path."""
    output_path = Path(artifacts_dir) / f"{stage_id}.md"
    parts = [
        f"# Task: {request['title']}",
        "",
        "## Request",
        request["body"].strip() or "(no request body)",
        "",
        "## Acceptance criteria",
        request["acceptance"].strip() or "(no acceptance criteria provided)",
        "",
        "## Artifacts from earlier stages",
    ]
    if prior_artifacts:
        for artifact in prior_artifacts:
            parts += ["", f"### {artifact['stage']}/{artifact['name']}", artifact["content"] or ""]
    else:
        parts.append("(none yet)")
    parts += ["", "## Output", f"Write this stage's output to: {output_path}"]
    return "\n".join(parts)


def run_process(args, *, cwd, env=None, shell=False, cancelled=None, poll_interval=CHECK_INTERVAL):
    """Run a subprocess, terminating it when cancelled() turns true.

    Returns a ProcessResult; cancelled results carry the post-termination return code.
    """
    process = subprocess.Popen(args, shell=shell, cwd=str(cwd), env=env, text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, errors="replace")
    while True:
        try:
            stdout, stderr = process.communicate(timeout=poll_interval)
            return ProcessResult(args=args, returncode=process.returncode,
                                 stdout=stdout or "", stderr=stderr or "")
        except subprocess.TimeoutExpired:
            pass
        if cancelled is not None and cancelled():
            process.terminate()
            try:
                process.communicate(timeout=TERMINATE_GRACE)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
            return ProcessResult(args=args, returncode=process.returncode,
                                 stdout="", stderr="", cancelled=True)


def run_agent(task, *, model, sessions_dir, contract_path, worktree,
              cancelled=None, poll_interval=CHECK_INTERVAL):
    """Invoke headless Kimchi for one agent stage with the contracted argv and environment."""
    argv = agent_command(task, model=model, sessions_dir=sessions_dir, contract_path=contract_path)
    env = {**os.environ, "KIMCHI_PERMISSIONS": "auto"}
    return run_process(argv, cwd=worktree, env=env, cancelled=cancelled, poll_interval=poll_interval)
