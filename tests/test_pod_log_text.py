"""Pod logs come back as text, not the repr of the response bytes (k8s_client.read_pod_log)."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from kubernetes import client
from kubernetes.client import rest

LOG = "2026-12-01T14:30:01Z [ERROR] NullPointerException\n2026-12-01T14:30:01Z [FATAL] exiting\n"


class _Raw:
    """What urllib3 hands the Kubernetes client: bytes, as from a real API server."""

    def __init__(self, status: int, data: bytes):
        self.status, self.reason, self.data = status, "OK" if status < 300 else "Not Found", data

    def getheaders(self):
        return {"content-type": "text/plain"}

    def getheader(self, name, default=None):
        return self.getheaders().get(name.lower(), default)


def _api(status: int = 200, body: bytes = LOG.encode()) -> client.CoreV1Api:
    def request(self, method, url, **kw):
        raw = _Raw(status, body)
        if kw.get("_preload_content", True):
            raw = rest.RESTResponse(raw)
        if not 200 <= raw.status <= 299:
            raise rest.ApiException(http_resp=raw)
        return raw

    patcher = patch.object(rest.RESTClientObject, "request", request)
    patcher.start()
    cfg = client.Configuration()
    cfg.host = "http://logs.invalid"
    api = client.CoreV1Api(client.ApiClient(cfg))
    api._patcher = patcher  # type: ignore[attr-defined]
    return api


@pytest.fixture
def core():
    api = _api()
    yield api
    api._patcher.stop()


def test_the_client_alone_returns_the_bytes_repr(core):
    """The bug: what every call site received before read_pod_log."""
    text = core.read_namespaced_pod_log("p", "ns")
    assert text.startswith("b'") and "\\n" in text


def test_read_pod_log_returns_the_text(core):
    from sre_agent.k8s_client import read_pod_log

    assert read_pod_log(core, "p", "ns", tail_lines=50) == LOG


def test_get_pod_logs_splits_real_lines(core):
    from sre_agent.k8s_tools.pods import get_pod_logs

    with patch("sre_agent.k8s_client.get_core_client", return_value=core):
        out = get_pod_logs.call({"namespace": "ns", "pod_name": "p"})
    text = out[0] if isinstance(out, tuple) else out
    assert "b'" not in text
    assert "NullPointerException" in text


def test_api_errors_still_raise():
    from sre_agent.k8s_client import read_pod_log

    api = _api(404, b'{"kind":"Status","code":404}')
    try:
        with pytest.raises(rest.ApiException):
            read_pod_log(api, "missing", "ns")
    finally:
        api._patcher.stop()


def test_mocked_string_results_pass_through():
    from unittest.mock import MagicMock

    from sre_agent.k8s_client import read_pod_log

    core = MagicMock()
    core.read_namespaced_pod_log.return_value = "line"
    assert read_pod_log(core, "p", "ns") == "line"
