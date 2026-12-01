"""Playbooks and pushed skill references (sre_agent/playbooks.py)."""

from __future__ import annotations

import pytest

from sre_agent.playbooks import (
    MAX_PLAYBOOK_CHARS,
    MAX_REFERENCE_CHARS,
    PLAYBOOKS,
    select_guidance,
    select_playbook,
    select_reference,
)


def _title(text: str) -> str:
    return text.splitlines()[0] if text else ""


@pytest.mark.parametrize(
    ("query", "mode", "title"),
    [
        (
            "The checkout service deployment broke after the last rollout. Roll it back to the last working version.",
            "sre",
            "## Playbook: make a change, then verify it",
        ),
        (
            "Scale the api deployment to 5 replicas and verify it worked",
            "sre",
            "## Playbook: make a change, then verify it",
        ),
        (
            "Check if all DaemonSets have pods running on every node. Are any nodes missing DaemonSet pods?",
            "sre",
            "## Playbook: which node or which pod",
        ),
        (
            "Clone the production overview dashboard, remove the network latency widget, and add a memory pressure chart.",
            "view_designer",
            "## Playbook: change an existing dashboard",
        ),
        ("Actually I meant the staging namespace", "sre", "## Playbook: a follow-up or a correction"),
    ],
)
def test_the_request_shape_picks_its_playbook(query, mode, title):
    assert _title(select_playbook(query, mode)) == title


def test_plain_incident_questions_get_no_playbook():
    """The runbooks cover incident types; a playbook is only for the request's shape."""
    assert select_playbook("pod api-server in production is crashlooping", "sre") == ""
    assert select_playbook("", "sre") == ""


def test_a_playbook_only_reaches_its_modes():
    assert select_playbook("Roll it back to the last working version", "view_designer") == ""
    assert select_playbook("Roll it back to the last working version", "security") == ""


def test_at_most_one_playbook():
    text = select_playbook("Actually, roll back the daemonset on every node and verify it", "sre")
    assert text.count("## Playbook:") == 1


@pytest.mark.parametrize("pb", PLAYBOOKS, ids=lambda pb: pb.name)
def test_every_playbook_is_a_procedure_within_budget(pb):
    assert len(pb.text) <= MAX_PLAYBOOK_CHARS
    assert "Done when:" in pb.text


def test_a_named_topic_pushes_its_reference():
    cert = select_reference("Is the checkout-tls certificate about to expire?", "sre")
    assert cert.startswith("## Reference: certificate-expiry")
    evict = select_reference("Why are pods being evicted from worker-2?", "sre")
    assert evict.startswith("## Reference: node-pressure")


def test_references_are_capped_and_point_to_the_rest(tmp_path, monkeypatch):
    import sre_agent.playbooks as pbmod

    ref_dir = tmp_path / "sre" / "references"
    ref_dir.mkdir(parents=True)
    (ref_dir / "certificate-expiry.md").write_text("line\n" * 2000)
    monkeypatch.setattr(pbmod, "_SKILLS_DIR", tmp_path)
    text = select_reference("tls certificate", "sre")
    assert len(text) < MAX_REFERENCE_CHARS + 200
    assert 'skill_load("sre", reference="certificate-expiry")' in text


def test_a_missing_reference_is_skipped(tmp_path, monkeypatch):
    import sre_agent.playbooks as pbmod

    monkeypatch.setattr(pbmod, "_SKILLS_DIR", tmp_path)
    assert select_reference("tls certificate", "sre") == ""


def test_guidance_lands_in_the_assembled_prompt():
    from sre_agent.prompt_builder import assemble_prompt
    from sre_agent.skill_loader import get_skill

    skill = get_skill("sre")
    _static, dynamic = assemble_prompt(skill, "Check if all DaemonSets have pods running on every node", "sre", [])
    assert "## Playbook: which node or which pod" in dynamic
    _static, dynamic = assemble_prompt(skill, "pod api-server is crashlooping", "sre", [])
    assert "## Playbook:" not in dynamic


def test_guidance_combines_one_playbook_and_one_reference():
    text = select_guidance("Roll back the ingress after the TLS certificate change", "sre")
    assert text.count("## Playbook:") == 1
    assert text.count("## Reference:") == 1
