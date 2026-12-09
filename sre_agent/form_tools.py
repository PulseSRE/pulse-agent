"""Hand a prepared form back to the UI instead of writing piecemeal.

``prepare_deploy_form`` validates what the person asked for and returns a
``form_prefill`` component. The UI shows it as a card that opens "Deploy an
app" with these values filled in, where the person reviews them, runs the
dry run and deploys. Nothing is created here: the tool is read-only, so a
deploy asked of chat goes through the same form, preview and RBAC as one
built by hand (JTBD D2, W6).

Environment values are plain configuration only. A key or value that looks
like a credential is refused with a pointer to a Secret reference, because
the prepared values travel through the chat and the browser.
"""

from __future__ import annotations

import re
from typing import Any

from .credential_redaction import redact_credentials
from .decorators import beta_tool
from .k8s_tools.validators import _validate_k8s_name, _validate_k8s_namespace

_IMAGE = re.compile(
    r"^(?:[a-zA-Z0-9.-]+(?::\d+)?/)?[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[\w][\w.-]{0,127})?(?:@sha256:[a-f0-9]{64})?$"
)
_GIT_URL = re.compile(r"^(https://|git@)[^\s]+$")
_ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRETISH_KEY = re.compile(r"(PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE_?KEY|CREDENTIAL)", re.I)
_QUANTITY_CPU = re.compile(r"^\d+(\.\d+)?m?$")
_QUANTITY_MEM = re.compile(r"^\d+(\.\d+)?(Ki|Mi|Gi|Ti|K|M|G|T)?$")
_TLS = {"edge", "reencrypt", "passthrough", "none"}


def _env_pairs(env: str) -> tuple[list[dict[str, str]], str | None]:
    pairs: list[dict[str, str]] = []
    for raw in [p for p in re.split(r"[,\n]", env or "") if p.strip()]:
        if "=" not in raw:
            return [], f"env entry {raw.strip()!r} is not KEY=value"
        key, value = raw.split("=", 1)
        key, value = key.strip(), value.strip()
        if not _ENV_KEY.match(key):
            return [], f"env name {key!r} is not a valid variable name"
        if _SECRETISH_KEY.search(key) or redact_credentials(f"{key}={value}") != f"{key}={value}":
            return [], (
                f"env {key} looks like a credential. Do not pass credentials through chat: "
                "create a Secret and reference it in the form's environment section instead."
            )
        pairs.append({"name": key, "value": value})
    return pairs, None


def build_deploy_prefill(
    name: str,
    namespace: str,
    image: str = "",
    git_url: str = "",
    git_ref: str = "",
    port: int = 0,
    replicas: int = 1,
    env: str = "",
    cpu_request: str = "",
    memory_request: str = "",
    expose_route: bool = True,
    tls: str = "edge",
) -> tuple[dict[str, Any] | None, str | None]:
    """The component, or the reason it cannot be prepared. Pure; shared by the tool and tests."""
    err = _validate_k8s_name(name) or _validate_k8s_namespace(namespace)
    if err:
        return None, err
    image, git_url = (image or "").strip(), (git_url or "").strip()
    if bool(image) == bool(git_url):
        return None, "Give exactly one source: an image, or a Git URL to build from."
    if image and not _IMAGE.match(image):
        return None, f"{image!r} is not an image reference (registry/repository:tag or @sha256:digest)."
    if git_url and not _GIT_URL.match(git_url):
        return None, f"{git_url!r} is not a Git URL (https:// or git@)."
    if not 0 <= int(port) <= 65535:
        return None, "port must be between 0 (none) and 65535."
    if not 0 <= int(replicas) <= 100:
        return None, "replicas must be between 0 and 100."
    if cpu_request and not _QUANTITY_CPU.match(cpu_request):
        return None, f"cpu_request {cpu_request!r} is not a CPU quantity such as 250m."
    if memory_request and not _QUANTITY_MEM.match(memory_request):
        return None, f"memory_request {memory_request!r} is not a memory quantity such as 256Mi."
    if tls not in _TLS:
        return None, f"tls must be one of {', '.join(sorted(_TLS))}."
    pairs, err = _env_pairs(env)
    if err:
        return None, err

    values: dict[str, Any] = {
        "name": name,
        "namespace": namespace,
        "source": {"type": "image", "image": image}
        if image
        else {"type": "git", "gitUrl": git_url, "gitRef": (git_ref or "").strip()},
        "port": str(int(port)) if port else "",
        "replicas": str(int(replicas)),
        "env": pairs,
        "resources": {"cpuRequest": cpu_request, "memRequest": memory_request},
        "expose": {"service": bool(port), "route": bool(port) and bool(expose_route), "tls": tls},
    }
    source = image or f"{git_url}{'#' + git_ref if git_ref else ''}"
    return {
        "kind": "form_prefill",
        "form": "deploy_app",
        "title": f"Deploy {name} in {namespace}",
        "summary": f"{source} · {int(replicas)} replica{'s' if int(replicas) != 1 else ''}"
        + (f" · port {int(port)}" + (" with a route" if values["expose"]["route"] else "") if port else ""),
        "values": values,
    }, None


@beta_tool
def prepare_deploy_form(
    name: str,
    namespace: str,
    image: str = "",
    git_url: str = "",
    git_ref: str = "",
    port: int = 0,
    replicas: int = 1,
    env: str = "",
    cpu_request: str = "",
    memory_request: str = "",
    expose_route: bool = True,
    tls: str = "edge",
):
    """Prepare "Deploy an app" with these values for the person to review and deploy. Creates nothing.

    Use this when someone asks to deploy, run or stand up an app from an image or a Git repository.
    Prefer it to apply_yaml for new apps: the form runs a dry run, checks quota, and builds the
    Deployment, Service, Route, probes and PodDisruptionBudget together.

    Args:
        name: App name (a Kubernetes name).
        namespace: Target namespace.
        image: Container image to run. Give this or git_url, not both.
        git_url: Git repository to build from (https:// or git@).
        git_ref: Branch or tag for git_url.
        port: Port the app listens on; 0 for none (no Service or Route).
        replicas: Number of replicas (0-100).
        env: Plain configuration as KEY=value pairs separated by commas. Never credentials.
        cpu_request: CPU request such as 250m.
        memory_request: Memory request such as 256Mi.
        expose_route: Expose the port outside the cluster with a Route.
        tls: Route TLS termination: edge, reencrypt, passthrough or none.
    """
    component, err = build_deploy_prefill(
        name, namespace, image, git_url, git_ref, port, replicas, env, cpu_request, memory_request, expose_route, tls
    )
    if err:
        return f"Cannot prepare the deploy: {err}"
    assert component is not None
    text = (
        f"Prepared {component['title']} ({component['summary']}). Nothing has been created: "
        "the person opens it in Deploy an app, reviews it, runs the dry run and deploys."
    )
    return (text, component)


FORM_TOOLS: list[Any] = [prepare_deploy_form]

from .tool_registry import register_tool

for _tool in FORM_TOOLS:
    register_tool(_tool, is_write=False, category="workloads")
