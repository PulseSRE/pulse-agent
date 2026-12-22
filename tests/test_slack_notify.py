"""Monitor notifications in Slack (sre_agent/slack/notify.py)."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import SecretStr

from sre_agent.monitor import webhook
from sre_agent.slack import notify

POD = [{"kind": "Pod", "namespace": "shop", "name": "cart-7d9f"}]


def _settings(webhook_url="https://hooks.slack.test/T/B/x", pulse_url="https://pulse.apps.example.com"):
    s = MagicMock()
    s.slack.webhook_url = SecretStr(webhook_url)
    s.slack.pulse_url = pulse_url
    return s


class TestFormat:
    def test_episode(self):
        with patch.object(notify, "get_settings", return_value=_settings()):
            msg = notify.format_event(
                "episode_opened",
                {
                    "severity": "critical",
                    "cause": "etcd lost its leader",
                    "summary": "3 leader changes",
                    "resources": POD,
                },
            )
        text = msg["text"]
        assert "*:red_circle: Critical: etcd lost its leader*" in text
        assert "A new incident started" in text
        assert "Affects: Pod shop/cart-7d9f" in text
        assert "<https://pulse.apps.example.com/inbox|Open in Pulse>" in text
        assert msg["blocks"][0]["text"]["text"] == text

    def test_fix_proposed_says_it_is_waiting(self):
        with patch.object(notify, "get_settings", return_value=_settings()):
            msg = notify.format_event("fix_proposed", {"title": "cart crashlooping", "proposal": "Restart cart"})
        assert "Fix waiting for approval: cart crashlooping" in msg["text"]
        assert "Restart cart" in msg["text"]

    def test_finding(self):
        with patch.object(notify, "get_settings", return_value=_settings()):
            msg = notify.format_event("finding", {"severity": "warning", "title": "Disk 91%"})
        assert ":large_orange_circle: Warning: Disk 91%" in msg["text"]

    def test_unknown_event_is_not_sent(self):
        assert notify.format_event("something_else", {}) is None

    def test_cluster_text_cannot_mention_or_link(self):
        """A pod name or alert text containing <!channel> must not page the channel."""
        with patch.object(notify, "get_settings", return_value=_settings()):
            msg = notify.format_event(
                "finding",
                {
                    "severity": "critical",
                    "title": "<!channel> wake up",
                    "summary": "see <https://evil.example|here> & more",
                    "resources": [{"kind": "Pod", "namespace": "x", "name": "<@U123>"}],
                },
            )
        text = msg["text"]
        assert "<!channel>" not in text and "<@U123>" not in text and "<https://evil" not in text
        assert "&lt;!channel&gt;" in text and "&amp; more" in text

    def test_long_text_is_clipped_and_resources_counted(self):
        many = [{"kind": "Pod", "namespace": "n", "name": f"p{i}"} for i in range(8)]
        with patch.object(notify, "get_settings", return_value=_settings()):
            msg = notify.format_event("finding", {"title": "x", "summary": "y" * 2000, "resources": many})
        assert "y" * 600 not in msg["text"] and "…" in msg["text"]
        assert "and 3 more" in msg["text"]

    def test_no_pulse_url_means_no_link(self):
        with patch.object(notify, "get_settings", return_value=_settings(pulse_url="")):
            msg = notify.format_event("finding", {"title": "x"})
        assert "Open in Pulse" not in msg["text"]


@pytest.mark.asyncio
class TestDelivery:
    async def test_posts_json_to_the_webhook(self):
        sent = {}

        def fake_send(url, message):
            sent["url"], sent["message"] = url, message

        with patch.object(notify, "get_settings", return_value=_settings()), patch.object(notify, "_send", fake_send):
            await notify.post_event("finding", {"title": "Disk 91%"})
        assert sent["url"] == "https://hooks.slack.test/T/B/x"
        assert "Disk 91%" in json.dumps(sent["message"])

    async def test_unconfigured_is_silent(self):
        send = MagicMock()
        with (
            patch.object(notify, "get_settings", return_value=_settings(webhook_url="")),
            patch.object(notify, "_send", send),
        ):
            await notify.post_event("finding", {"title": "x"})
        send.assert_not_called()

    async def test_failure_never_raises_and_never_logs_the_url(self, caplog):
        def boom(url, message):
            raise OSError(f"cannot reach {url}")

        with patch.object(notify, "get_settings", return_value=_settings()), patch.object(notify, "_send", boom):
            await notify.post_event("finding", {"title": "x"})
        assert "hooks.slack.test" not in caplog.text
        assert "Slack notification failed (finding): OSError" in caplog.text

    async def test_monitor_events_reach_slack_and_the_generic_webhook(self):
        with (
            patch("sre_agent.slack.notify.post_event", new=AsyncMock()) as slack,
            patch.object(webhook, "_post_webhook", new=AsyncMock()) as generic,
        ):
            await webhook.notify_episode_opened("ep-1", {"title": "etcd lost its leader", "severity": "critical"})
        slack.assert_awaited_once()
        assert slack.await_args.args[0] == "episode_opened"
        generic.assert_awaited_once()

    async def test_slack_failure_does_not_stop_the_generic_webhook(self):
        with (
            patch.object(notify, "get_settings", return_value=_settings()),
            patch.object(notify, "_send", side_effect=OSError("down")),
            patch.object(webhook, "_post_webhook", new=AsyncMock()) as generic,
        ):
            await webhook._post("finding", {"title": "x"})
        generic.assert_awaited_once()
