"""Incident log, assignment and postmortem on inbox items (sre_agent/incident.py, migration 045).

Against the real test database: the log merges creation, audited status
changes and inbox_activity in time order; notes and outside actions are
validated and stored; assignment changes the owner and says who it was;
the postmortem draft is built from records (no model) and publishing
stores it, creates linked follow-up tasks and resolves when asked.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(autouse=True)
def _clean():
    from sre_agent.db import get_database

    db = get_database()
    for table in ("inbox_items", "inbox_activity", "user_interactions"):
        db.execute(f"DELETE FROM {table}")
    db.commit()
    yield
    for table in ("inbox_items", "inbox_activity", "user_interactions"):
        db.execute(f"DELETE FROM {table}")
    db.commit()


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("PULSE_AGENT_WS_TOKEN", "test-token-incident")
    monkeypatch.setenv("PULSE_AGENT_MEMORY", "0")
    with (
        patch("sre_agent.k8s_client._initialized", True),
        patch("sre_agent.k8s_client._load_k8s"),
        patch("sre_agent.k8s_client.get_core_client", return_value=MagicMock()),
        patch("sre_agent.k8s_client.get_apps_client"),
        patch("sre_agent.k8s_client.get_custom_client"),
        patch("sre_agent.k8s_client.get_version_client"),
    ):
        from sre_agent.api import app

        yield TestClient(app, raise_server_exceptions=False)


def _headers(user: str = "alice"):
    return {"Authorization": "Bearer test-token-incident", "X-Forwarded-User": user}


def _incident(**overrides) -> str:
    from sre_agent.inbox import create_inbox_item

    item = {
        "item_type": "finding",
        "title": "Checkout errors in payments",
        "severity": "critical",
        "namespace": "payments",
        "created_by": "system:monitor",
        "resources": [],
        "metadata": {
            "investigation_summary": "Argo sync set DB_POOL_SIZE from 50 to 5.",
            "investigation_confidence": 0.82,
        },
    }
    item.update(overrides)
    return create_inbox_item(item)


def test_migration_045_creates_inbox_activity_and_is_idempotent():
    from sre_agent.db import get_database
    from sre_agent.db_migrations import MIGRATIONS, _migrate_045_inbox_activity

    assert MIGRATIONS[-1] == (45, "inbox_activity", _migrate_045_inbox_activity)
    _migrate_045_inbox_activity(get_database())
    _migrate_045_inbox_activity(get_database())
    row = get_database().fetchone("SELECT to_regclass('public.inbox_activity') AS t")
    assert row["t"] == "inbox_activity"


def test_notes_and_outside_actions_land_in_the_log_in_order(client):
    item_id = _incident()
    r1 = client.post(
        f"/inbox/{item_id}/notes", json={"text": "PR #388 was meant for staging only"}, headers=_headers("bob")
    )
    r2 = client.post(
        f"/inbox/{item_id}/notes",
        json={"text": "argocd app set payments-app --sync-policy none", "kind": "external_action"},
        headers=_headers("alice"),
    )
    assert r1.status_code == 201 and r2.status_code == 201
    entries = client.get(f"/inbox/{item_id}/activity", headers=_headers()).json()["entries"]
    assert [(e["kind"], e["actor"]) for e in entries] == [
        ("opened", "system:monitor"),
        ("note", "bob"),
        ("external_action", "alice"),
    ]


def test_status_changes_from_the_audit_appear_in_the_log(client):
    item_id = _incident()
    assert client.post(f"/inbox/{item_id}/acknowledge", headers=_headers("carol")).status_code == 200
    entries = client.get(f"/inbox/{item_id}/activity", headers=_headers()).json()["entries"]
    assert ("status", "carol", "acknowledged") in [(e["kind"], e["actor"], e["text"]) for e in entries]


@pytest.mark.parametrize(
    ("body", "detail"),
    [
        ({"text": "   "}, "empty"),
        ({"text": "x" * 4001}, "longer than"),
        ({"text": "ok", "kind": "shell"}, "kind must be"),
        ({"text": 5}, "must be text"),
    ],
)
def test_bad_notes_are_refused(client, body, detail):
    item_id = _incident()
    r = client.post(f"/inbox/{item_id}/notes", json=body, headers=_headers())
    assert r.status_code == 422 and detail in r.json()["detail"]


def test_control_characters_are_stripped_from_notes(client):
    item_id = _incident()
    r = client.post(f"/inbox/{item_id}/notes", json={"text": "ran\x1b[31m it\x00"}, headers=_headers())
    assert r.json()["text"] == "ran[31m it"


def test_unknown_item_is_404(client):
    assert client.get("/inbox/nope/activity", headers=_headers()).status_code == 404
    assert client.post("/inbox/nope/notes", json={"text": "x"}, headers=_headers()).status_code == 404


def test_assign_changes_owner_and_records_who(client):
    from sre_agent.inbox import get_inbox_item

    item_id = _incident()
    client.post(f"/inbox/{item_id}/assign", json={"assignee": "bob"}, headers=_headers("alice"))
    r = client.post(f"/inbox/{item_id}/assign", json={"assignee": "group:payments-oncall"}, headers=_headers("alice"))
    assert r.status_code == 200
    assert r.json()["text"] == "assigned to group:payments-oncall (was bob)"
    assert get_inbox_item(item_id)["claimed_by"] == "group:payments-oncall"


@pytest.mark.parametrize("who", ["", "bob smith", "-x", None, "a" * 300])
def test_assign_refuses_bad_names(client, who):
    item_id = _incident()
    assert client.post(f"/inbox/{item_id}/assign", json={"assignee": who}, headers=_headers()).status_code == 422


def test_assign_refuses_a_resolved_item(client):
    from sre_agent.inbox import update_item_status

    item_id = _incident()
    assert update_item_status(item_id, "claimed", actor="alice")
    assert update_item_status(item_id, "resolved", actor="alice")
    r = client.post(f"/inbox/{item_id}/assign", json={"assignee": "bob"}, headers=_headers())
    assert r.status_code == 409


def test_postmortem_draft_is_built_from_records(client):
    item_id = _incident()
    client.post(f"/inbox/{item_id}/notes", json={"text": "meant for staging"}, headers=_headers("bob"))
    draft = client.get(f"/inbox/{item_id}/postmortem", headers=_headers()).json()
    assert draft["published"] is None
    text = draft["draft"]
    assert "Checkout errors in payments. Open for" in text and "severity critical" in text
    assert "Argo sync set DB_POOL_SIZE from 50 to 5. (investigation confidence 0.82)" in text
    assert 'bob · note "meant for staging"' in text
    assert "_Write what helped._" in text


def test_draft_without_investigation_asks_for_the_cause(client):
    item_id = _incident(metadata={})
    text = client.get(f"/inbox/{item_id}/postmortem", headers=_headers()).json()["draft"]
    assert "_Not established by an investigation. Write what caused it._" in text


def test_publish_creates_linked_follow_ups_and_resolves(client):
    from sre_agent.inbox import get_inbox_item

    item_id = _incident()
    r = client.post(
        f"/inbox/{item_id}/postmortem",
        json={
            "text": "## Summary\n14 minutes of checkout errors.",
            "follow_ups": [
                {"title": "Revert DB_POOL_SIZE in Git", "assignee": "bob", "due_date": 1_799_000_000},
                {"title": "Alert on pg connection wait > 500ms"},
            ],
            "resolve": True,
        },
        headers=_headers("alice"),
    )
    assert r.status_code == 200
    out = r.json()
    assert out["resolved"] is True and len(out["follow_up_ids"]) == 2
    first, second = (get_inbox_item(i) for i in out["follow_up_ids"])
    assert first["item_type"] == "task" and first["claimed_by"] == "bob" and first["due_date"] == 1_799_000_000
    assert first["metadata"]["parent_item_id"] == item_id and second["claimed_by"] is None
    incident = get_inbox_item(item_id)
    assert incident["status"] == "resolved" and incident["claimed_by"] == "alice"
    assert incident["metadata"]["postmortem"]["revision"] == 1
    assert incident["metadata"]["postmortem"]["published_by"] == "alice"
    kinds = [e["kind"] for e in client.get(f"/inbox/{item_id}/activity", headers=_headers()).json()["entries"]]
    assert kinds.count("follow_up_created") == 2 and "postmortem_published" in kinds


def test_republish_bumps_revision_and_keeps_earlier_follow_ups(client):
    item_id = _incident()
    a = client.post(
        f"/inbox/{item_id}/postmortem", json={"text": "v1", "follow_ups": [{"title": "one"}]}, headers=_headers()
    ).json()
    b = client.post(f"/inbox/{item_id}/postmortem", json={"text": "v2"}, headers=_headers()).json()
    assert b["postmortem"]["revision"] == 2 and b["postmortem"]["text"] == "v2"
    assert b["postmortem"]["follow_up_ids"] == a["follow_up_ids"]
    assert b["resolved"] is False


def test_an_invalid_follow_up_creates_nothing(client):
    from sre_agent.db import get_database

    item_id = _incident()
    r = client.post(
        f"/inbox/{item_id}/postmortem",
        json={"text": "pm", "follow_ups": [{"title": "fine"}, {"title": "bad due", "due_date": "tomorrow"}]},
        headers=_headers(),
    )
    assert r.status_code == 422
    assert get_database().fetchone("SELECT COUNT(*) AS n FROM inbox_items WHERE item_type = 'task'")["n"] == 0


def test_incident_routes_require_auth(client):
    item_id = _incident()
    assert client.get(f"/inbox/{item_id}/activity").status_code == 401
    assert client.post(f"/inbox/{item_id}/notes", json={"text": "x"}).status_code == 401


def test_fix_history_filters_by_finding(client):
    """The incident page asks for the fixes of its own finding."""
    import time as _time

    from sre_agent.db import get_database

    db = get_database()
    db.execute("DELETE FROM actions")
    now = int(_time.time() * 1000)
    for i, finding in enumerate(["f-mine", "f-other", "f-mine"]):
        db.execute(
            "INSERT INTO actions (id, finding_id, timestamp, category, tool, input, status) "
            "VALUES (?, ?, ?, 'crashloop', 'delete_pod', '{}', 'completed')",
            (f"act{i}", finding, now - i),
        )
    db.commit()
    try:
        r = client.get("/fix-history?finding_id=f-mine", headers=_headers())
        assert r.status_code == 200
        assert sorted(a["id"] for a in r.json()["actions"]) == ["act0", "act2"]
        assert client.get("/fix-history?finding_id=x' OR '1'='1", headers=_headers()).json()["total"] == 0
    finally:
        db.execute("DELETE FROM actions")
        db.commit()
