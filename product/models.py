"""Validation and serialization for the product data model."""

from datetime import datetime, timezone
import json
from pathlib import Path


MAX_ID = (1 << 63) - 1


class ValidationError(ValueError):
    pass


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text(value, field, *, nonempty=False):
    if not isinstance(value, str) or (nonempty and not value.strip()):
        expected = "a non-empty string" if nonempty else "a string"
        raise ValidationError(f"{field} must be {expected}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValidationError(f"{field} must contain valid Unicode") from None
    return value


def optional_id(data, field):
    if field not in data:
        return None
    value = data[field]
    if type(value) is not int or not 1 <= value <= MAX_ID:
        raise ValidationError(f"{field} must be a positive integer ID")
    return value


def repo_directory(value):
    value = text(value, "repo_path", nonempty=True)
    try:
        path = Path(value).expanduser().resolve(strict=True)
        if path.is_dir():
            return str(path)
    except (OSError, RuntimeError, ValueError):
        pass
    raise ValidationError("repo_path must name an existing directory")


def _check_update(data, allowed):
    if not data:
        raise ValidationError(f"Supply at least one of: {', '.join(allowed)}")
    for field in data:
        if field not in allowed:
            raise ValidationError(f"{field} is not an editable field")


def project_fields(data, *, partial=False):
    if partial:
        _check_update(data, ("name", "repo_path", "github_url", "default_workflow_id"))
    fields = {}
    if not partial or "name" in data:
        fields["name"] = text(data.get("name"), "name", nonempty=True)
    if not partial or "repo_path" in data:
        fields["repo_path"] = repo_directory(data.get("repo_path"))
    if "github_url" in data:
        fields["github_url"] = text(data["github_url"], "github_url")
    if "default_workflow_id" in data:
        fields["default_workflow_id"] = optional_id(data, "default_workflow_id")
    return fields


def definition_json(definition):
    if not isinstance(definition, dict):
        raise ValidationError("definition must be a JSON object")
    stages = definition.get("stages")
    if not isinstance(stages, list) or not stages:
        raise ValidationError("definition.stages must be a non-empty array")
    seen = set()
    for index, stage in enumerate(stages):
        field = f"definition.stages[{index}]"
        if not isinstance(stage, dict):
            raise ValidationError(f"{field} must be an object")
        stage_id = text(stage.get("id"), f"{field}.id", nonempty=True)
        if stage_id in seen:
            raise ValidationError(f"{field}.id must be unique")
        seen.add(stage_id)
        text(stage.get("name"), f"{field}.name", nonempty=True)
        stage_type = stage.get("type")
        if stage_type not in ("agent", "deterministic", "human"):
            raise ValidationError(f"{field}.type must be agent, deterministic, or human")
        if stage_type == "agent":
            text(stage.get("agent"), f"{field}.agent", nonempty=True)
        if stage_type == "deterministic":
            text(stage.get("command"), f"{field}.command", nonempty=True)
    try:
        return json.dumps(definition, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValidationError("definition must contain valid JSON values") from None


def workflow_fields(data, *, partial=False):
    if partial:
        _check_update(data, ("name", "definition"))
    fields = {}
    if not partial or "name" in data:
        fields["name"] = text(data.get("name"), "name", nonempty=True)
    if not partial or "definition" in data:
        fields["definition_json"] = definition_json(data.get("definition"))
    return fields


def request_fields(data):
    return {
        "title": text(data.get("title"), "title", nonempty=True),
        "body": text(data.get("body", ""), "body"),
        "acceptance": text(data.get("acceptance", ""), "acceptance"),
        "workflow_id": optional_id(data, "workflow_id"),
    }


def decision_fields(data):
    return {
        "decided_by": text(data.get("decided_by", "local"), "decided_by"),
        "note": text(data["note"], "note") if "note" in data else None,
        "stage": text(data["stage"], "stage", nonempty=True) if "stage" in data else None,
    }


def workflow_row(row):
    result = dict(row)
    result["definition"] = json.loads(result.pop("definition_json"))
    return result


def event_row(row):
    result = dict(row)
    data = result.pop("data_json")
    result["data"] = json.loads(data) if data is not None else None
    return result
