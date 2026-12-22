"""A failure is reported as a failure, not as an answer."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from kubernetes.client.rest import ApiException

from sre_agent.api.ws_endpoints import _describe_agent_error, _off_loop
from sre_agent.gitops_tools import argo_unchecked_note
from sre_agent.monitor.investigation_pipeline import outcome_from_plan


def _phase(pid, produces=()):
    return SimpleNamespace(id=pid, produces=list(produces))


def _output(status, summary="", **findings):
    return SimpleNamespace(
        status=status,
        evidence_summary=summary,
        findings=findings,
        phase_id="triage",
        confidence=0.0,
        evidence=[],
        security_notes=None,
        actions_taken=[],
        tool_calls=[],
    )


class TestFailedPlans:
    template = SimpleNamespace(id="node-pressure-v1", phases=[_phase("triage"), _phase("diagnose", ["root_cause"])])

    def _outcome(self, outputs):
        return outcome_from_plan(self.template, SimpleNamespace(status="partial", phase_outputs=outputs))

    def test_a_plan_whose_model_calls_failed_is_failed(self):
        error = "Execution error: AuthenticationError: 401 Invalid bearer token"
        outcome = self._outcome({"triage": _output("failed", error)})
        assert outcome.status == "failed"
        assert "401" in outcome.error
        assert outcome.plan_result is None  # so no postmortem is written

    def test_a_failed_diagnosis_is_failed_even_if_verify_ran(self):
        outcome = self._outcome(
            {"triage": _output("complete"), "diagnose": _output("failed", "timed out"), "verify": _output("complete")}
        )
        assert outcome.status == "failed"

    def test_a_diagnosis_survives_a_later_failure(self):
        outcome = self._outcome(
            {"diagnose": _output("complete", "disk full", root_cause="disk full"), "verify": _output("failed", "x")}
        )
        assert outcome.status == "completed"
        assert outcome.suspected_cause == "disk full"


class _ApiError(Exception):
    def __init__(self, text, status=None):
        super().__init__(text)
        self.status_code = status


class TestErrorText:
    @pytest.mark.parametrize("text", ["Failed to generate a reply", "column accurate does not exist", "migrate failed"])
    def test_words_containing_rate_are_not_a_rate_limit(self, text):
        assert "rate limit" not in _describe_agent_error(_ApiError(text))[0]

    def test_statuses(self):
        assert "rate limit" in _describe_agent_error(_ApiError("slow down", 429))[0]
        assert "credentials" in _describe_agent_error(_ApiError("invalid x-api-key", 401))[0]
        detail, steps = _describe_agent_error(_ApiError("Your credit balance is too low to access the API", 400))
        assert "out of API credits" in detail and "Billing" in steps[0]


class TestArgoUnchecked:
    def _note(self, status, groups=("argoproj.io",)):
        custom, apis = MagicMock(), MagicMock()
        custom.list_cluster_custom_object.side_effect = ApiException(status=status) if status else None
        apis.get_api_versions.return_value = SimpleNamespace(groups=[SimpleNamespace(name=g) for g in groups])
        with (
            patch("sre_agent.gitops_tools.get_custom_client", return_value=custom),
            patch("sre_agent.gitops_tools.get_core_client"),
            patch("kubernetes.client.ApisApi", return_value=apis),
        ):
            return argo_unchecked_note()

    def test_unreadable_applications_are_said(self):
        assert "you may not list them" in self._note(403)
        assert "HTTP 500" in self._note(500)

    def test_nothing_to_say_when_read_or_not_installed(self):
        assert self._note(None) == ""
        assert self._note(404) == ""
        # RBAC answers before the API is looked up: 403 without Argo CD installed.
        assert self._note(403, groups=("apps",)) == ""


def test_the_timeline_says_when_alerts_could_not_be_read(monkeypatch):
    import sre_agent.timeline_tools as tl

    core = MagicMock()
    core.list_event_for_all_namespaces.return_value = SimpleNamespace(items=[])
    core.list_namespaced_event.return_value = SimpleNamespace(items=[])
    core.connect_get_namespaced_service_proxy_with_path.side_effect = ApiException(status=403)
    apps = MagicMock()
    apps.list_namespaced_deployment.return_value = SimpleNamespace(items=[])
    apps.list_namespaced_replica_set.return_value = SimpleNamespace(items=[])
    monkeypatch.setattr(tl, "get_core_client", lambda: core)
    monkeypatch.setattr(tl, "get_apps_client", lambda: apps)
    monkeypatch.setattr(tl, "get_custom_client", MagicMock())
    monkeypatch.delenv("ALERTMANAGER_URL", raising=False)
    result = tl.correlate_incident.call({"namespace": "shop"})
    text = result[0] if isinstance(result, tuple) else str(result)
    assert "Could not read" in text and "alerts" in text


def test_impact_is_unknown_when_the_graph_cannot_be_read(monkeypatch):
    import asyncio

    import sre_agent.api.topology_rest as topo

    monkeypatch.setattr(topo, "_get_finding_from_db", lambda _i: {"resources": "Deployment:shop:web"})
    monkeypatch.setattr("sre_agent.dependency_graph.get_dependency_graph", MagicMock(side_effect=RuntimeError("down")))
    monkeypatch.setattr(topo, "require_user_token", lambda _t: None, raising=False)
    result = asyncio.run(topo.get_finding_impact("f1", user_token="t"))
    assert result["risk_level"] == "unknown"
    assert result["affected_pods"] is None


@pytest.mark.asyncio
async def test_off_loop_keeps_what_the_call_recorded():
    from contextvars import ContextVar

    var: ContextVar[str] = ContextVar("picked", default="")

    def route(x):
        var.set(x)
        return x.upper()

    assert await _off_loop(route, "sre") == "SRE"
    assert var.get() == "sre"
