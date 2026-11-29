"""Inbox follow-ups found after v2.39.0, each pinned against the real database.

1. Reset left 'claimed' and 'in_progress' items behind, while its docstring
   and confirmation said pinned and claimed work goes too; the dialog's
   number was the needs-attention count, not what a reset archives.
2. Severity badges covered critical and warning only, so "low" items were
   counted in needs-attention with no badge.
3. A finding whose auto-fix gave up was listed twice: its own item, and the
   "Auto-fix stopped" item that explains it.
4. The Activity list could not be filtered to fixes that held or did not
   hold, and the summary never counted "verified, then recurred".
"""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest

EPISODE_INDEX = "sre_agent.monitor.episodes.symptom_keys_by_episode"
OPEN_EPISODES = "sre_agent.monitor.episodes.list_open"


@pytest.fixture(autouse=True)
def _clean_inbox():
    from sre_agent.db import get_database

    db = get_database()
    db.execute("DELETE FROM inbox_items")
    db.commit()
    with patch(EPISODE_INDEX, return_value={}):
        yield
    db.execute("DELETE FROM inbox_items")
    db.commit()


def _item(key: str, severity: str | None = "critical", **overrides):
    item = {
        "item_type": "task",
        "title": f"Item {key}",
        "summary": "s",
        "severity": severity,
        "confidence": 0.9,
        "noise_score": 0.0,
        "namespace": "prod",
        "resources": [],
        "correlation_key": key,
        "created_by": "system:monitor",
    }
    item.update(overrides)
    return item


def _set_status(item_id: str, status: str) -> None:
    from sre_agent.db import get_database

    db = get_database()
    db.execute("UPDATE inbox_items SET status = ? WHERE id = ?", (status, item_id))
    db.commit()


# -- 1. Reset --------------------------------------------------------------


class TestReset:
    @pytest.fixture(autouse=True)
    def _no_real_reset_record(self):
        """A real reset row moves the restart baseline for every later test."""
        from unittest.mock import MagicMock

        from sre_agent.monitor import baseline

        repo = MagicMock()
        repo.record.return_value = 1
        with patch("sre_agent.repositories.reset_repo.get_reset_repo", return_value=repo):
            yield
        baseline.invalidate()

    def _seed(self) -> dict[str, str]:
        from sre_agent.inbox import create_inbox_item, snooze_item

        ids = {
            status: create_inbox_item(_item(f"crashloop:prod:Pod/{status}"))
            for status in ("new", "triaged", "claimed", "in_progress", "agent_review_failed", "agent_cleared")
        }
        for status, item_id in ids.items():
            if status != "new":
                _set_status(item_id, status)
        ids["info"] = create_inbox_item(_item("network_policy_gaps:cluster", "info"))
        ids["snoozed"] = create_inbox_item(_item("nodes::Node/a"))
        snooze_item(ids["snoozed"], 4)
        ids["resolved"] = create_inbox_item(_item("nodes::Node/b"))
        _set_status(ids["resolved"], "resolved")
        return ids

    def test_claimed_and_in_progress_items_are_archived(self):
        from sre_agent.inbox import get_inbox_item, reset_inbox

        ids = self._seed()
        with patch(OPEN_EPISODES, return_value=[]), patch("sre_agent.inbox._current_restart_counts", return_value={}):
            result = reset_inbox("sre@example.com")
        assert get_inbox_item(ids["claimed"])["status"] == "archived"
        assert get_inbox_item(ids["in_progress"])["status"] == "archived"
        assert get_inbox_item(ids["resolved"])["status"] == "resolved"
        assert result["items_archived"] == 8

    def test_the_preview_counts_what_the_reset_archives(self):
        """Not needs-attention: info, snoozed and agent-cleared items go too."""
        from sre_agent.inbox import get_inbox_stats, reset_inbox, reset_preview

        self._seed()
        with patch(OPEN_EPISODES, return_value=[{"id": "ep-1"}]):
            preview = reset_preview()
        assert get_inbox_stats()["needs_attention"] < preview["items"]
        assert preview["episodes"] == 1
        with patch(OPEN_EPISODES, return_value=[]), patch("sre_agent.inbox._current_restart_counts", return_value={}):
            assert reset_inbox("sre@example.com")["items_archived"] == preview["items"]

    def test_the_preview_names_pinned_and_claimed_work(self):
        from sre_agent.db import get_database
        from sre_agent.inbox import create_inbox_item, reset_preview

        item_id = create_inbox_item(_item("crashloop:prod:Pod/api"))
        db = get_database()
        db.execute(
            "UPDATE inbox_items SET status = 'claimed', claimed_by = 'alice', pinned_by = '[\"bob\"]' WHERE id = ?",
            (item_id,),
        )
        db.commit()
        with patch(OPEN_EPISODES, return_value=[]):
            assert reset_preview() == {"items": 1, "pinned": 1, "claimed": 1, "episodes": 0}

    def test_unreadable_episodes_are_unknown_not_zero(self):
        from sre_agent.inbox import reset_preview

        with patch(OPEN_EPISODES, side_effect=RuntimeError("db down")):
            assert reset_preview()["episodes"] is None


# -- 2. Low severity -------------------------------------------------------


def test_severity_counts_add_up_to_needs_attention():
    from sre_agent.inbox import create_inbox_item, get_inbox_stats

    create_inbox_item(_item("a", "critical"))
    create_inbox_item(_item("b", "warning"))
    create_inbox_item(_item("c", "low"))
    create_inbox_item(_item("d", None))
    create_inbox_item(_item("e", "info"))  # not needs-attention
    stats = get_inbox_stats()
    assert (stats["critical"], stats["warning"], stats["low"]) == (1, 1, 2)
    assert stats["critical"] + stats["warning"] + stats["low"] == stats["needs_attention"] == 4


# -- 3. Escalated findings -------------------------------------------------


def _seed_escalation(target: str = "crashloop:prod:Pod/api") -> tuple[str, str]:
    from sre_agent.inbox import create_inbox_item
    from sre_agent.monitor.fix_breaker import ESCALATION_CREATOR, escalation_key

    finding = create_inbox_item(_item(target))
    escalation = create_inbox_item(
        _item(
            escalation_key(target),
            title="Auto-fix stopped on Deployment prod/api: the image cannot be pulled",
            created_by=ESCALATION_CREATOR,
        )
    )
    return finding, escalation


class TestEscalatedFindings:
    def test_the_finding_is_folded_under_its_escalation(self):
        from sre_agent.inbox import create_inbox_item, get_inbox_stats, list_inbox_items

        finding, escalation = _seed_escalation()
        other = create_inbox_item(_item("oom:prod:Pod/worker"))
        listed = list_inbox_items(status="__needs_attention__")
        stats = get_inbox_stats()
        shown = {i["id"] for i in listed["items"]}
        assert shown == {escalation, other}
        assert finding not in shown
        assert listed["collapsedIntoEscalations"] == stats["collapsed_into_escalations"] == 1
        assert stats["needs_attention"] == 2

    def test_grouped_lists_fold_it_too(self):
        from sre_agent.inbox import create_inbox_item, list_inbox_items

        _finding, escalation = _seed_escalation()
        create_inbox_item(_item("crashloop:prod:Pod/api"))  # a duplicate of the finding
        listed = list_inbox_items(status="__needs_attention__", group_by="correlation")
        every = {i["id"] for i in listed["items"]} | {i["id"] for g in listed["groups"] for i in g["items"]}
        assert every == {escalation}
        assert listed["collapsedIntoEscalations"] == 2

    def test_the_finding_returns_when_the_escalation_resolves(self):
        from sre_agent.inbox import list_inbox_items

        finding, escalation = _seed_escalation()
        _set_status(escalation, "resolved")
        shown = {i["id"] for i in list_inbox_items(status="__needs_attention__")["items"]}
        assert finding in shown

    def test_an_unreadable_escalation_list_hides_nothing(self):
        from sre_agent.inbox import list_inbox_items

        finding, escalation = _seed_escalation()
        with patch(
            "sre_agent.repositories.inbox_repo.InboxRepository.fetch_open_by_creator",
            side_effect=RuntimeError("db down"),
        ):
            shown = {i["id"] for i in list_inbox_items(status="__needs_attention__")["items"]}
        assert shown == {finding, escalation}


# -- 4. Fix history: held / did not hold -----------------------------------


class TestFixVerification:
    @pytest.fixture(autouse=True)
    def _actions(self):
        from sre_agent.db import get_database

        db = get_database()
        db.execute("DELETE FROM actions")
        now = int(time.time() * 1000)
        for i, vs in enumerate(["verified", "verified", "still_failing", "verified_then_recurred", None]):
            db.execute(
                "INSERT INTO actions (id, finding_id, timestamp, category, tool, input, status, verification_status) "
                "VALUES (?, ?, ?, 'crashloop', 'delete_pod', '{}', 'completed', ?)",
                (f"a{i}", f"f{i}", now - i, vs),
            )
        db.commit()
        yield
        db.execute("DELETE FROM actions")
        db.commit()

    def test_filter_to_fixes_that_held(self):
        from sre_agent.monitor.actions import get_fix_history

        held = get_fix_history(filters={"verification": "held"})
        assert {a["id"] for a in held["actions"]} == {"a0", "a1"}
        assert held["total"] == 2

    def test_filter_to_fixes_that_did_not_hold(self):
        from sre_agent.monitor.actions import get_fix_history

        not_held = get_fix_history(filters={"verification": "not_held"})
        assert {a["id"] for a in not_held["actions"]} == {"a2", "a3"}

    def test_an_unknown_value_filters_nothing(self):
        from sre_agent.monitor.actions import get_fix_history

        assert get_fix_history(filters={"verification": "x' OR 1=1 --"})["total"] == 5

    def test_the_summary_counts_recurred(self):
        from sre_agent.api.fix_rest import get_fix_history_summary

        v = get_fix_history_summary(7)["verification"]
        assert (v["resolved"], v["still_failing"], v["recurred"], v["pending"]) == (2, 1, 1, 1)

    def test_the_rest_route_rejects_other_values(self, monkeypatch):
        from unittest.mock import MagicMock

        from fastapi.testclient import TestClient

        monkeypatch.setenv("PULSE_AGENT_WS_TOKEN", "tok-fix-verify")
        monkeypatch.setenv("PULSE_AGENT_MEMORY", "0")
        headers = {"Authorization": "Bearer tok-fix-verify"}
        with (
            patch("sre_agent.k8s_client._initialized", True),
            patch("sre_agent.k8s_client._load_k8s"),
            patch("sre_agent.k8s_client.get_core_client", return_value=MagicMock()),
        ):
            from sre_agent.api import app

            client = TestClient(app, raise_server_exceptions=False)
            ok = client.get("/fix-history?verification=not_held", headers=headers)
            bad = client.get("/fix-history?verification=verified", headers=headers)
        assert ok.status_code == 200 and ok.json()["total"] == 2
        assert bad.status_code == 422
