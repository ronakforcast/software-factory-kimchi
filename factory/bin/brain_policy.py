"""Brain injection shared by the ordinary and Ferment launchers.

The factory brain is the operator-curated memory injected into every pipeline
agent's system prompt. The policy is deliberately separate from protected
factory/config.json: a missing, unreadable or over-cap brain never fails a
launch, it only changes the appended prompt text. Pipeline agents read the
brain but never write it; only the operator does.
"""

from pathlib import Path

MAX_LINES = 200
BRAIN_PATH = Path("factory") / "brain.md"
TRUNCATION_MARKER = "<!-- factory-brain: truncated -->"
BRAIN_HEADER = (
    f"The following {BRAIN_PATH.as_posix()} is read-only context curated by "
    "the operator; pipeline agents must never edit it."
)


def brain_text(repo):
    """Return the brain text capped at MAX_LINES, or None when unusable.

    A missing or unreadable brain injects nothing. An over-cap brain is
    truncated to its first MAX_LINES - 1 lines plus one marker line, so the
    returned text is never longer than MAX_LINES lines.
    """
    try:
        text = (Path(repo) / BRAIN_PATH).read_text()
    except (OSError, UnicodeError):
        return None
    lines = text.splitlines()
    if len(lines) <= MAX_LINES:
        return text
    return "\n".join(lines[: MAX_LINES - 1] + [TRUNCATION_MARKER]) + "\n"


def system_prompt(repo, contract_text):
    """Append the brain to an agent contract, or return the contract as-is."""
    brain = brain_text(repo)
    if brain is None:
        return contract_text
    contract = contract_text.rstrip("\n") if contract_text else ""
    return f"{contract}\n\n{BRAIN_HEADER}\n{brain}"
