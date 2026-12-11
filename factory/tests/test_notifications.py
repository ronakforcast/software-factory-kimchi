import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
import notifications


SLACK_URL = "https://hooks.slack.com/services/TEST/SENTINEL/SECRET"
DISCORD_URL = "https://discord.com/api/webhooks/123/SENTINEL"


class NotificationTestCase(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.factory = Path(self.tempdir.name)
        self.job_dir = self.factory / "jobs" / "013-test"
        self.job_dir.mkdir(parents=True)
        self.job = {
            "id": "013-test",
            "issue": 13,
            "title": "Slack notifications",
            "pr_url": "https://example.test/pr/13",
            "cost_usd": 1.236,
        }
        self.settings = {
            "events": {
                event: {"enabled": True, "template": event + " {job_id} {mention}"}
                for event in ("escalated", "failed", "succeeded")
            },
            "mentions": {"slack": "", "discord": ""},
        }
        self.write_settings()
        self.env = mock.patch.dict(os.environ, {}, clear=True)
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tempdir.cleanup()

    def write_settings(self):
        (self.factory / "notifications.json").write_text(json.dumps(self.settings))

    def response(self, status=200):
        response = mock.MagicMock()
        response.getcode.return_value = status
        response.__enter__.return_value = response
        return response

    def notify(self, old="build", new="needs-human", urlopen=None):
        stderr = io.StringIO()
        with mock.patch.object(notifications.urllib.request, "urlopen", urlopen or mock.Mock()) as mocked:
            with redirect_stderr(stderr):
                notifications.notify_transition(old, new, self.job, factory_dir=self.factory)
        return mocked, stderr.getvalue()

    def enable_url(self, url=SLACK_URL):
        os.environ["FACTORY_NOTIFICATION_WEBHOOK_URL"] = url

    def test_no_webhook_is_silent_and_disabled_events_do_not_request(self):
        mocked, warning = self.notify()
        mocked.assert_not_called()
        self.assertEqual("", warning)

        self.enable_url()
        for event, old in (("escalated", "build"), ("failed", "gate"), ("succeeded", "approve")):
            with self.subTest(event=event):
                self.settings["events"][event]["enabled"] = False
                self.write_settings()
                mocked, warning = self.notify(old, "merged" if event == "succeeded" else "needs-human")
                mocked.assert_not_called()
                self.assertEqual("", warning)
                self.settings["events"][event]["enabled"] = True
                self.write_settings()

    def test_environment_webhook_takes_precedence_over_local_file(self):
        (self.factory / "notifications.local.json").write_text(
            json.dumps({"webhook_url": DISCORD_URL})
        )
        self.assertEqual(
            DISCORD_URL,
            notifications.resolve_webhook(environ={}, local_path=self.factory / "notifications.local.json"),
        )
        self.assertEqual(
            SLACK_URL,
            notifications.resolve_webhook(
                environ={"FACTORY_NOTIFICATION_WEBHOOK_URL": SLACK_URL},
                local_path=self.factory / "notifications.local.json",
            ),
        )

    def test_webhook_platform_detection_and_rejection(self):
        self.assertEqual("slack", notifications.detect_platform(SLACK_URL))
        self.assertEqual("discord", notifications.detect_platform(DISCORD_URL))
        self.assertEqual(
            "discord",
            notifications.detect_platform("https://discordapp.com/api/webhooks/123/token"),
        )
        rejected = [
            "http://hooks.slack.com/services/TEST/TOKEN",
            "http://discord.com/api/webhooks/123/token",
            "https://hooks.slack.com.evil.test/services/TEST/TOKEN",
            "https://discord.com.evil.test/api/webhooks/123/token",
            "https://hooks.slack.com/not-services/TEST/TOKEN",
            "https://discord.com/other/123/token",
            "https://example.test/services/TEST/TOKEN",
            "https://example.test/api/webhooks/123/token",
        ]
        for url in rejected:
            with self.subTest(url=url):
                self.assertIsNone(notifications.detect_platform(url))

    @mock.patch.object(notifications.urllib.request, "urlopen")
    def test_slack_payload_shape(self, urlopen):
        urlopen.return_value = self.response(204)
        sent, status = notifications.send_webhook(SLACK_URL, "slack", "hello")
        self.assertTrue(sent)
        self.assertEqual(204, status)
        request = urlopen.call_args.args[0]
        self.assertEqual({"text": "hello"}, json.loads(request.data))
        self.assertEqual("application/json", request.headers["Content-type"])
        self.assertEqual(5, urlopen.call_args.kwargs["timeout"])

    @mock.patch.object(notifications.urllib.request, "urlopen")
    def test_discord_payload_shape_and_allowed_mentions(self, urlopen):
        urlopen.return_value = self.response()
        sent, status = notifications.send_webhook(
            DISCORD_URL, "discord", "hello", "<@&123456789012345678>"
        )
        self.assertTrue(sent)
        self.assertEqual(200, status)
        request = urlopen.call_args.args[0]
        self.assertEqual(
            {
                "content": "hello",
                "allowed_mentions": {"parse": [], "roles": ["123456789012345678"]},
            },
            json.loads(request.data),
        )

    def test_all_relevant_transitions_send_exactly_once(self):
        self.enable_url()
        cases = [
            ("gate", "needs-human", "failed"),
            ("review", "needs-human", "failed"),
            ("build", "needs-human", "escalated"),
            ("approve", "needs-human", "escalated"),
            ("merging", "needs-human", "escalated"),
            ("approve", "merged", "succeeded"),
            ("build", "merged", "succeeded"),
        ]
        for old, new, event in cases:
            with self.subTest(old=old, new=new):
                with mock.patch.object(notifications, "send_webhook", return_value=(True, 200)) as send:
                    notifications.notify_transition(old, new, self.job, factory_dir=self.factory)
                send.assert_called_once()
                self.assertTrue(send.call_args.args[2].startswith(event))

    def test_non_final_failures_and_unrelated_transitions_do_not_send(self):
        self.enable_url()
        for old, new in (("gate", "build"), ("review", "build"), ("spec", "build"),
                         ("build", "gate"), ("review", "approve"), ("approve", "merging")):
            with self.subTest(old=old, new=new):
                with mock.patch.object(notifications, "send_webhook") as send:
                    notifications.notify_transition(old, new, self.job, factory_dir=self.factory)
                send.assert_not_called()

    def test_custom_template_placeholders_reason_pr_and_cost(self):
        self.enable_url()
        self.settings["events"]["escalated"]["template"] = (
            "{job_id}|{issue_number}|{issue_title}|{pr_url}|{reason}|{cost}"
        )
        self.write_settings()
        (self.job_dir / "decision.md").write_text("ESCALATE\n\nHuman review is needed.\n")
        with mock.patch.object(notifications, "send_webhook", return_value=(True, 200)) as send:
            notifications.notify_transition("build", "needs-human", self.job, factory_dir=self.factory)
        self.assertEqual(
            "013-test|13|Slack notifications|https://example.test/pr/13|"
            "Human review is needed.|$1.24",
            send.call_args.args[2],
        )

    def test_empty_optional_values_and_empty_mention_whitespace(self):
        self.job["pr_url"] = None
        message = notifications.render_message(
            "  {mention}  {job_id}|{pr_url}|{reason}|{cost}",
            self.job, "", "slack", "",
        )
        self.assertEqual("013-test|||$1.24", message)

    def test_valid_mention_targets(self):
        for target in ("<@U012ABCDE>", "<!subteam^S012ABCDE>"):
            self.assertEqual(target, notifications.validated_mention("slack", target))
        for target in ("<@123456789012345678>", "<@&123456789012345678>"):
            self.assertEqual(target, notifications.validated_mention("discord", target))

    def test_malformed_mention_targets_are_rejected_and_warned(self):
        self.enable_url()
        self.settings["mentions"]["slack"] = "<@U123> @channel"
        self.write_settings()
        with mock.patch.object(notifications, "send_webhook", return_value=(True, 200)) as send:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                notifications.notify_transition("build", "needs-human", self.job, factory_dir=self.factory)
        self.assertIn("invalid mention ignored", stderr.getvalue())
        self.assertNotIn("<@U123>", send.call_args.args[2])
        self.assertNotIn("SECRET", stderr.getvalue())
        for target in ("@channel", "<@123>", "<!channel>", "<@U123>junk", "<@&123>"):
            with self.subTest(target=target):
                self.assertEqual("", notifications.validated_mention("slack", target))

    def test_slack_issue_title_and_raw_template_cannot_inject_mentions(self):
        attack = "@channel @HeRe @everyone <@123> <!subteam^S123> &"
        self.job["title"] = attack
        message = notifications.render_message(
            attack + "|{issue_title}|{mention}", self.job, "", "slack", "<@U012ABCDE>"
        )
        lowered = message.lower()
        self.assertNotIn("@channel", lowered)
        self.assertNotIn("@here", lowered)
        self.assertNotIn("@everyone", lowered)
        self.assertNotIn("<@123>", message)
        self.assertNotIn("<!subteam^S123>", message)
        self.assertIn("&lt;@123&gt;", message)
        self.assertIn("&amp;", message)
        self.assertEqual(1, message.count("<@U012ABCDE>"))

    def test_discord_injection_is_neutralized_and_allowlist_is_restrictive(self):
        self.enable_url(DISCORD_URL)
        attack = "@channel @here @everyone <@123> <@&456> <!subteam^S123>"
        self.job["title"] = attack
        self.settings["mentions"]["discord"] = "<@&789>"
        self.settings["events"]["escalated"]["template"] = attack + "|{issue_title}|{mention}"
        self.write_settings()
        urlopen = mock.Mock(return_value=self.response())
        self.notify(urlopen=urlopen)
        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual({"parse": [], "roles": ["789"]}, payload["allowed_mentions"])
        self.assertTrue(payload["content"].endswith("<@&789>"))
        self.assertNotIn("@channel", payload["content"].lower())
        self.assertNotIn("@here", payload["content"].lower())
        self.assertNotIn("@everyone", payload["content"].lower())

    def test_discord_empty_mention_allows_no_users_or_roles(self):
        with mock.patch.object(notifications.urllib.request, "urlopen", return_value=self.response()) as urlopen:
            notifications.send_webhook(DISCORD_URL, "discord", "hello <@123>")
        payload = json.loads(urlopen.call_args.args[0].data)
        self.assertEqual({"parse": []}, payload["allowed_mentions"])

    def test_unknown_placeholder_and_invalid_template_skip_message(self):
        self.enable_url()
        for template in ("{unknown}", "{unclosed", "{job_id!r}", "{job_id:>10}"):
            with self.subTest(template=template):
                self.settings["events"]["escalated"]["template"] = template
                self.write_settings()
                with mock.patch.object(notifications, "send_webhook") as send:
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        notifications.notify_transition("build", "needs-human", self.job, factory_dir=self.factory)
                send.assert_not_called()
                self.assertIn("job=013-test", stderr.getvalue())
                self.assertNotIn("SECRET", stderr.getvalue())

    def test_timeout_url_error_and_http_error_are_non_raising_and_redacted(self):
        errors = [
            TimeoutError("timeout " + SLACK_URL),
            urllib.error.URLError("failed " + SLACK_URL),
            urllib.error.HTTPError(SLACK_URL, 500, "server error " + SLACK_URL, {}, None),
        ]
        self.enable_url()
        for error in errors:
            with self.subTest(error=type(error).__name__):
                urlopen = mock.Mock(side_effect=error)
                mocked, warning = self.notify(urlopen=urlopen)
                mocked.assert_called_once()
                self.assertIn("warning", warning)
                self.assertIn("job=013-test", warning)
                self.assertIn("event=escalated", warning)
                self.assertIn("platform=slack", warning)
                self.assertNotIn("SENTINEL", warning)
                self.assertNotIn("SECRET", warning)
                if isinstance(error, urllib.error.HTTPError):
                    self.assertIn("HTTP 500", warning)

    def test_non_2xx_response_warns_without_secret(self):
        self.enable_url(DISCORD_URL)
        _, warning = self.notify(urlopen=mock.Mock(return_value=self.response(503)))
        self.assertIn("HTTP 503", warning)
        self.assertIn("platform=discord", warning)
        self.assertNotIn("SENTINEL", warning)

    def test_invalid_webhook_warns_without_echoing_url(self):
        self.enable_url("https://example.test/services/SENTINEL")
        mocked, warning = self.notify()
        mocked.assert_not_called()
        self.assertIn("invalid webhook URL", warning)
        self.assertNotIn("SENTINEL", warning)


if __name__ == "__main__":
    unittest.main()
