"""What Pulse learns in one person's chat is not offered to anyone else.

Chat reads the cluster with the person's own permissions, so an answer can hold
things a colleague may not see. The shared context and remembered incidents
carry an owner; the monitor's own have none and are shared.
"""

from __future__ import annotations

import pytest

from sre_agent import request_context
from sre_agent.context_bus import ContextBus, ContextEntry


@pytest.fixture
def as_user():
    token = request_context._current_user.set(None)
    yield request_context.set_current_user
    request_context._current_user.reset(token)


def _entry(summary: str, owner: str = "") -> ContextEntry:
    return ContextEntry(source="sre_agent", category="diagnosis", summary=summary, details={}, owner=owner)


def test_a_chat_answer_reaches_only_the_person_who_asked():
    bus = ContextBus()
    bus.publish(_entry("hr-payroll password rotation failed", owner="alice"))
    bus.publish(_entry("node worker-2 NotReady"))  # the monitor's
    assert "hr-payroll" in bus.build_context_prompt(viewer="alice")
    for viewer in ("bob", "", "anonymous"):
        prompt = bus.build_context_prompt(viewer=viewer)
        assert "hr-payroll" not in prompt
        assert "worker-2" in prompt


def test_an_unidentified_chat_is_shown_to_nobody():
    bus = ContextBus()
    bus.publish(_entry("found in an anonymous chat", owner="anonymous"))
    for viewer in ("anonymous", "", "bob"):
        assert "anonymous chat" not in bus.build_context_prompt(viewer=viewer)


def test_remembered_chats_stay_with_their_owner(as_user):
    from sre_agent.memory import MemoryManager

    manager = MemoryManager()
    as_user("alice")
    manager.start_turn("s1")
    manager.finish_turn("why is hr-payroll crashlooping", "The payroll secret expired", session_id="s1")
    manager.store_incident({"query": "monitor saw checkout crashlooping", "resolution": "bad image"})

    seen = "why is hr-payroll crashlooping"
    assert seen in str(manager.augment_prompt("base", "hr-payroll crashlooping again"))
    as_user("bob")
    prompt = str(manager.augment_prompt("base", "hr-payroll crashlooping again"))
    assert seen not in prompt
    assert "checkout" in prompt
    as_user("anonymous")
    assert seen not in str(manager.augment_prompt("base", "hr-payroll crashlooping again"))


def test_the_memory_tool_does_not_quote_someone_elses_chat(as_user):
    from sre_agent.memory import MemoryManager
    from sre_agent.memory.memory_tools import search_past_incidents

    manager = MemoryManager()
    as_user("alice")
    manager.start_turn("s1")
    manager.finish_turn("why is hr-payroll crashlooping", "The payroll secret expired", session_id="s1")
    as_user("bob")
    assert "payroll" not in search_past_incidents.call({"query": "hr-payroll crashlooping"})


def test_a_runbook_learned_from_a_chat_does_not_quote_it(as_user):
    from sre_agent.memory import MemoryManager

    manager = MemoryManager()
    as_user("alice")
    manager.start_turn("s1")
    for tool in ("describe_pod", "get_pod_logs", "rollback_deployment"):
        manager.record_tool_call(tool, {}, session_id="s1")
    manager.finish_turn("hr-payroll is crashlooping", "fixed", user_confirmed=True, session_id="s1")
    runbooks = manager.store.list_runbooks()
    assert runbooks
    assert all("payroll" not in r["description"] for r in runbooks)


def test_migration_hides_existing_chat_memory():
    from sre_agent.db import get_database
    from sre_agent.db_migrations import _migrate_046_chat_memory_owner
    from sre_agent.memory.store import IncidentStore

    store = IncidentStore()
    chat = store.record_incident("why is hr-payroll down", [{"name": "list_pods"}], "x", duration_seconds=4.2)
    monitor = store.record_incident("Auto-fix for crashloop", [{"name": "delete_pod"}], "x")
    db = get_database()
    _migrate_046_chat_memory_owner(db)
    db.commit()
    owners = {r["id"]: r["owner"] for r in db.fetchall("SELECT id, owner FROM incidents")}
    assert (owners[chat], owners[monitor]) == ("anonymous", "")
