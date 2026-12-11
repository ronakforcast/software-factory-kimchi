"""Best-effort Slack and Discord notifications for factory job transitions."""

import json
import os
import re
import string
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

FACTORY = Path(__file__).resolve().parents[1]
SETTINGS_PATH = FACTORY / "notifications.json"
LOCAL_SETTINGS_PATH = FACTORY / "notifications.local.json"
PLACEHOLDERS = {
    "job_id", "issue_number", "issue_title", "pr_url", "reason", "cost", "mention",
}
EVENTS = {
    ("gate", "needs-human"): "failed",
    ("review", "needs-human"): "failed",
    ("build", "needs-human"): "escalated",
    ("approve", "needs-human"): "escalated",
    ("merging", "needs-human"): "escalated",
}


def event_for_transition(old_stage, new_stage):
    """Return the event for a completed transition, if it is notifiable."""
    if new_stage == "merged":
        return "succeeded"
    return EVENTS.get((old_stage, new_stage))


def load_settings(path=SETTINGS_PATH):
    with open(path, encoding="utf-8") as f:
        settings = json.load(f)
    if not isinstance(settings, dict):
        raise ValueError("settings must be an object")
    return settings


def resolve_webhook(environ=None, local_path=LOCAL_SETTINGS_PATH):
    """Resolve the environment webhook, falling back to the local settings file."""
    environ = os.environ if environ is None else environ
    url = environ.get("FACTORY_NOTIFICATION_WEBHOOK_URL", "").strip()
    if url:
        return url
    if not local_path.exists():
        return ""
    with open(local_path, encoding="utf-8") as f:
        local = json.load(f)
    if not isinstance(local, dict):
        raise ValueError("local settings must be an object")
    url = local.get("webhook_url", "")
    if not isinstance(url, str):
        raise ValueError("webhook_url must be a string")
    return url.strip()


def detect_platform(url):
    """Validate a webhook URL and return its platform, or None."""
    try:
        parsed = urllib.parse.urlsplit(url)
        host = (parsed.hostname or "").lower()
        path = parsed.path
    except (TypeError, ValueError):
        return None
    if parsed.scheme.lower() != "https":
        return None
    if host == "hooks.slack.com" and path.startswith("/services/") and len(path) > len("/services/"):
        return "slack"
    if host in {"discord.com", "discordapp.com"} and path.startswith("/api/webhooks/") \
            and len(path) > len("/api/webhooks/"):
        return "discord"
    return None


def validated_mention(platform, target):
    """Return a configured mention only when it is valid for the platform."""
    if not isinstance(target, str) or not target:
        return ""
    patterns = {
        "slack": r"(?:<@U[A-Z0-9]+>|<!subteam\^S[A-Z0-9]+>)",
        "discord": r"(?:<@[0-9]+>|<@&[0-9]+>)",
    }
    return target if re.fullmatch(patterns[platform], target) else ""


def sanitize_text(text, platform):
    """Make ordinary template text incapable of creating a webhook mention."""
    text = re.sub(r"@(channel|here|everyone)\b",
                  lambda match: "@\u200b" + match.group(1), str(text), flags=re.I)
    if platform == "slack":
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text


def _decision_reason(job, factory_dir):
    if not factory_dir:
        factory_dir = FACTORY
    path = factory_dir / "jobs" / job["id"] / "decision.md"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    return text.split("\n", 1)[1].strip() if "\n" in text else ""


def render_message(template, job, reason, platform, mention):
    """Render documented placeholders without formatting user-controlled text."""
    fields = {
        "job_id": str(job.get("id", "")),
        "issue_number": str(job.get("issue", "")),
        "issue_title": str(job.get("title", "")),
        "pr_url": str(job.get("pr_url") or ""),
        "reason": reason or "",
        "cost": f"${float(job.get('cost_usd', 0)):.2f}",
    }
    if not mention:
        template = re.sub(r"(?m)^[ \t]*\{mention\}[ \t]*(?:\n|$)", "", template)
        template = re.sub(r"[ \t]*\{mention\}[ \t]*", "", template)
    parsed = list(string.Formatter().parse(template))
    for _, field, format_spec, conversion in parsed:
        if field is not None and (field not in PLACEHOLDERS or format_spec or conversion):
            raise ValueError("invalid notification template")

    parts = []
    for literal, field, _, _ in parsed:
        parts.append(sanitize_text(literal, platform))
        if field is not None:
            parts.append(mention if field == "mention" else sanitize_text(fields[field], platform))
    return "".join(parts)


def send_webhook(url, platform, message, mention=""):
    """Send one webhook request and return (success, HTTP status)."""
    payload = {"text": message}
    if platform == "discord":
        allowed = {"parse": []}
        if mention:
            kind = "roles" if mention.startswith("<@&") else "users"
            allowed[kind] = [mention.removeprefix("<@&").removeprefix("<@").removesuffix(">")]
        payload = {"content": message, "allowed_mentions": allowed}
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            status = response.getcode()
            return 200 <= status < 300, status
    except urllib.error.HTTPError as e:
        return False, e.code


def _warning(job, event, platform, detail, status=None):
    location = f" platform={platform}" if platform else ""
    http = f" HTTP {status}" if status is not None else ""
    print(f"factory notifications: warning: job={job.get('id', '')} event={event}{location}{http}: {detail}",
          file=sys.stderr)


def notify_transition(old_stage, new_stage, job, *, factory_dir=None):
    """Notify for a completed transition; every failure is local and best-effort."""
    event = event_for_transition(old_stage, new_stage)
    if event is None:
        return
    platform = None
    try:
        factory_dir = Path(factory_dir) if factory_dir else FACTORY
        settings = load_settings(factory_dir / "notifications.json")
        event_settings = settings.get("events", {}).get(event, {})
        if not isinstance(event_settings, dict) or not event_settings.get("enabled", False):
            return
        url = resolve_webhook(local_path=factory_dir / "notifications.local.json")
        if not url:
            return
        platform = detect_platform(url)
        if platform is None:
            _warning(job, event, platform, "invalid webhook URL")
            return
        mentions = settings.get("mentions", {})
        target = mentions.get(platform, "") if isinstance(mentions, dict) else ""
        mention = validated_mention(platform, target)
        if target and not mention:
            _warning(job, event, platform, "invalid mention ignored")
        reason = _decision_reason(job, factory_dir) if new_stage == "needs-human" else ""
        message = render_message(event_settings.get("template", ""), job, reason, platform, mention)
        sent, status = send_webhook(url, platform, message, mention)
        if not sent:
            _warning(job, event, platform, "delivery failed", status)
    except urllib.error.HTTPError as e:
        _warning(job, event, platform, "delivery failed", e.code)
    except Exception:
        # Deliberately omit exception text: URL errors can echo the webhook secret.
        _warning(job, event, platform, "notification failed")
