"""prepare_deploy_form: validated values handed back as a form_prefill component; nothing created."""

from __future__ import annotations

import pytest

from sre_agent.form_tools import build_deploy_prefill, prepare_deploy_form


def _call(**kw):
    return prepare_deploy_form.fn(**kw) if hasattr(prepare_deploy_form, "fn") else prepare_deploy_form(**kw)


def test_image_deploy_becomes_a_prefill_component():
    comp, err = build_deploy_prefill(
        "web",
        "shop",
        image="quay.io/acme/web:1.4",
        port=8080,
        replicas=2,
        env="LOG_LEVEL=info, REGION=us-east-1",
        cpu_request="250m",
        memory_request="256Mi",
    )
    assert err is None
    assert comp == {
        "kind": "form_prefill",
        "form": "deploy_app",
        "title": "Deploy web in shop",
        "summary": "quay.io/acme/web:1.4 · 2 replicas · port 8080 with a route",
        "values": {
            "name": "web",
            "namespace": "shop",
            "source": {"type": "image", "image": "quay.io/acme/web:1.4"},
            "port": "8080",
            "replicas": "2",
            "env": [{"name": "LOG_LEVEL", "value": "info"}, {"name": "REGION", "value": "us-east-1"}],
            "resources": {"cpuRequest": "250m", "memRequest": "256Mi"},
            "expose": {"service": True, "route": True, "tls": "edge"},
        },
    }


def test_git_source_and_no_port_means_no_service_or_route():
    comp, err = build_deploy_prefill("api", "shop", git_url="https://github.com/acme/api", git_ref="main")
    assert err is None
    assert comp["values"]["source"] == {"type": "git", "gitUrl": "https://github.com/acme/api", "gitRef": "main"}
    assert comp["values"]["expose"] == {"service": False, "route": False, "tls": "edge"}
    assert comp["summary"] == "https://github.com/acme/api#main · 1 replica"


@pytest.mark.parametrize(
    ("kw", "why"),
    [
        ({"name": "Web", "namespace": "shop", "image": "x:1"}, "name"),
        ({"name": "web", "namespace": "shop"}, "exactly one source"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "git_url": "https://g/x"}, "exactly one source"),
        ({"name": "web", "namespace": "shop", "image": "Bad Image"}, "not an image reference"),
        ({"name": "web", "namespace": "shop", "git_url": "ftp://x"}, "not a Git URL"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "port": 70000}, "port"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "replicas": 500}, "replicas"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "cpu_request": "lots"}, "cpu_request"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "memory_request": "1 gig"}, "memory_request"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "tls": "ssl"}, "tls"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "env": "NOEQUALS"}, "not KEY=value"),
        ({"name": "web", "namespace": "shop", "image": "x:1", "env": "1BAD=x"}, "not a valid variable name"),
    ],
)
def test_invalid_input_is_refused_with_a_reason(kw, why):
    comp, err = build_deploy_prefill(**kw)
    assert comp is None and why in err


@pytest.mark.parametrize("env", ["DB_PASSWORD=hunter2", "API_KEY=abc", "GITHUB_TOKEN=ghp_x", "URL=postgres://u:p@db/x"])
def test_credentials_are_refused_and_pointed_at_a_secret(env):
    comp, err = build_deploy_prefill("web", "shop", image="x:1", env=env)
    assert comp is None
    assert "looks like a credential" in err and "Secret" in err


def test_tool_returns_text_and_component_and_says_nothing_was_created():
    out = _call(name="web", namespace="shop", image="nginx:1.25", port=80)
    text, comp = out
    assert "Nothing has been created" in text
    assert comp["kind"] == "form_prefill"


def test_tool_refusal_is_plain_text():
    out = _call(name="web", namespace="shop")
    assert isinstance(out, str) and out.startswith("Cannot prepare the deploy:")


def test_registered_read_only_in_workloads():
    from sre_agent.tool_categories import get_tool_category
    from sre_agent.tool_discovery import discover_tools
    from sre_agent.tool_registry import WRITE_TOOL_NAMES

    assert "prepare_deploy_form" in discover_tools()
    assert get_tool_category("prepare_deploy_form") == "workloads"
    assert "prepare_deploy_form" not in WRITE_TOOL_NAMES


def test_form_prefill_component_is_registered():
    from sre_agent.component_registry import get_component

    c = get_component("form_prefill")
    assert c is not None and c.required_fields == ["form", "values"]
