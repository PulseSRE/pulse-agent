"""Shared Kubernetes client initialization and helpers."""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from kubernetes import client, config
from kubernetes.client.rest import ApiException

from .errors import classify_api_error

logger = logging.getLogger("pulse_agent")

_initialized = False
_clients: dict[str, Any] = {}

# CRI-O socket paths (OpenShift uses CRI-O, not Docker)
CRIO_SOCKET_PATHS = [
    "/var/run/crio/crio.sock",
    "/run/crio/crio.sock",
]
CONTAINER_RUNTIME_SOCKET = None

_user_token_var: ContextVar[str | None] = ContextVar("_user_token", default=None)
_user_api_client_var: ContextVar[Any] = ContextVar("_user_api_client", default=None)
_require_user_token_var: ContextVar[bool] = ContextVar("_require_user_token", default=False)

_SYSTEM_NS_PREFIXES = ("openshift-", "kube-")

SYSTEM_SECRET_TYPES: frozenset[str] = frozenset(
    {
        "kubernetes.io/service-account-token",
        "kubernetes.io/dockercfg",
        "kubernetes.io/dockerconfigjson",
    }
)


def is_system_namespace(name: str, *, include_default: bool = True) -> bool:
    """Return True if the namespace is a platform/system namespace."""
    if name.startswith(_SYSTEM_NS_PREFIXES):
        return True
    if name == "openshift":
        return True
    return bool(include_default and name == "default")


def get_current_user_token() -> str | None:
    """Return the current user's bearer token, or None if using SA."""
    return _user_token_var.get()


def _check_user_token_required() -> None:
    """Raise 401 if we're in a user context but have no token."""
    if _require_user_token_var.get():
        raise ApiException(status=401, reason="No user token available — session may have expired")


def _get_user_api_client(token: str) -> client.ApiClient:
    """Return a cached ApiClient configured with the user's bearer token."""
    cached = _user_api_client_var.get()
    if cached is not None:
        return cached
    _load_k8s()
    cfg = client.Configuration.get_default_copy()
    cfg.refresh_api_key_hook = None
    cfg.api_key = {"authorization": f"Bearer {token}"}
    cfg.api_key_prefix = {}
    api_client = client.ApiClient(configuration=cfg)
    _user_api_client_var.set(api_client)
    return api_client


@contextmanager
def user_token_context(token: str | None):
    """Set the user's bearer token for the duration of the context."""
    from .config import get_settings

    if not get_settings().agent.token_forwarding or not token:
        yield
        return
    reset_req = _require_user_token_var.set(True)
    reset_tok = _user_token_var.set(token)
    reset_cli = _user_api_client_var.set(None)
    try:
        yield
    finally:
        _user_token_var.reset(reset_tok)
        _user_api_client_var.reset(reset_cli)
        _require_user_token_var.reset(reset_req)


def _detect_container_runtime() -> str | None:
    """Detect the container runtime socket (CRI-O preferred for OpenShift)."""
    # Check explicit override first
    explicit = os.environ.get("CONTAINER_RUNTIME_ENDPOINT", "")
    if explicit:
        return explicit
    # Check CRI-O sockets
    for path in CRIO_SOCKET_PATHS:
        if os.path.exists(path):
            return f"unix://{path}"
    # Check containerd
    if os.path.exists("/run/containerd/containerd.sock"):
        return "unix:///run/containerd/containerd.sock"
    # Check Docker (legacy)
    if os.path.exists("/var/run/docker.sock"):
        return "unix:///var/run/docker.sock"
    return None


def _load_k8s() -> None:
    """Load kubeconfig or in-cluster config (idempotent)."""
    global _initialized, CONTAINER_RUNTIME_SOCKET
    if _initialized:
        return
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()
    CONTAINER_RUNTIME_SOCKET = _detect_container_runtime()
    if CONTAINER_RUNTIME_SOCKET:
        logger.info("Detected container runtime: %s", CONTAINER_RUNTIME_SOCKET)
    _initialized = True

    # Increase connection pool for parallel tool execution
    configuration = client.Configuration.get_default_copy()
    configuration.connection_pool_maxsize = 20
    client.Configuration.set_default(configuration)


def get_core_client() -> client.CoreV1Api:
    token = _user_token_var.get()
    if token:
        return client.CoreV1Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "core" not in _clients:
        _clients["core"] = client.CoreV1Api()
    return _clients["core"]


def get_apps_client() -> client.AppsV1Api:
    token = _user_token_var.get()
    if token:
        return client.AppsV1Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "apps" not in _clients:
        _clients["apps"] = client.AppsV1Api()
    return _clients["apps"]


def get_authorization_client() -> client.AuthorizationV1Api:
    """SelfSubjectAccessReview client — answers "can *I* do this" for whichever
    identity is active (forwarded user token, else the service account)."""
    token = _user_token_var.get()
    if token:
        return client.AuthorizationV1Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "authorization" not in _clients:
        _clients["authorization"] = client.AuthorizationV1Api()
    return _clients["authorization"]


def get_custom_client() -> client.CustomObjectsApi:
    token = _user_token_var.get()
    if token:
        return client.CustomObjectsApi(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "custom" not in _clients:
        _clients["custom"] = client.CustomObjectsApi()
    return _clients["custom"]


def get_version_client() -> client.VersionApi:
    token = _user_token_var.get()
    if token:
        return client.VersionApi(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "version" not in _clients:
        _clients["version"] = client.VersionApi()
    return _clients["version"]


def get_rbac_client() -> client.RbacAuthorizationV1Api:
    token = _user_token_var.get()
    if token:
        return client.RbacAuthorizationV1Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "rbac" not in _clients:
        _clients["rbac"] = client.RbacAuthorizationV1Api()
    return _clients["rbac"]


def get_networking_client() -> client.NetworkingV1Api:
    token = _user_token_var.get()
    if token:
        return client.NetworkingV1Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "networking" not in _clients:
        _clients["networking"] = client.NetworkingV1Api()
    return _clients["networking"]


def get_policy_client() -> client.PolicyV1Api:
    token = _user_token_var.get()
    if token:
        return client.PolicyV1Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "policy" not in _clients:
        _clients["policy"] = client.PolicyV1Api()
    return _clients["policy"]


def get_batch_client() -> client.BatchV1Api:
    token = _user_token_var.get()
    if token:
        return client.BatchV1Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "batch" not in _clients:
        _clients["batch"] = client.BatchV1Api()
    return _clients["batch"]


def get_autoscaling_client() -> client.AutoscalingV2Api:
    token = _user_token_var.get()
    if token:
        return client.AutoscalingV2Api(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "autoscaling" not in _clients:
        _clients["autoscaling"] = client.AutoscalingV2Api()
    return _clients["autoscaling"]


def get_apis_client() -> client.ApisApi:
    token = _user_token_var.get()
    if token:
        return client.ApisApi(api_client=_get_user_api_client(token))
    _check_user_token_required()
    _load_k8s()
    if "apis" not in _clients:
        _clients["apis"] = client.ApisApi()
    return _clients["apis"]


def get_raw_json(path: str, operation: str = "", *, query: dict[str, str] | None = None, accept: str = "") -> Any:
    """GET an arbitrary API server path and return the decoded JSON body.

    Returns a ToolError on failure.

    Deliberately takes the raw ``_preload_content=False`` route rather than the
    client's typed deserialiser. The typed route wants ``response_types_map``
    keyed by status code; three call sites passed the long-removed
    ``response_type="object"`` instead, so every call raised TypeError. Each
    site caught it and returned its own "Error fetching ..." string, which is
    how kubectl-explain, API group discovery and the generic describe tool
    could all be dead at once without a single log line saying so.

    Goes through ``get_core_client()``, so it uses the request user's token
    when token forwarding is on and the kubeconfig out of cluster. ``query``
    adds query parameters; ``accept`` sets the Accept header (for example the
    Table API's ``application/json;as=Table;g=meta.k8s.io;v=v1``).
    """
    import json

    api_client = get_core_client().api_client
    try:
        resp = api_client.call_api(
            path,
            "GET",
            query_params=list((query or {}).items()),
            header_params={"Accept": accept} if accept else None,
            auth_settings=["BearerToken"],
            _preload_content=False,
        )
    except ApiException as e:
        return classify_api_error(e, operation or path)
    raw = resp[0] if isinstance(resp, tuple) else resp
    data = raw.data if hasattr(raw, "data") else raw.read()
    return json.loads(data)


def read_pod_log(core: Any, name: str, namespace: str, **kwargs: Any) -> str:
    """A pod's log as text.

    ``CoreV1Api.read_namespaced_pod_log`` returns the body through the client's
    ``str`` deserializer, which on kubernetes 35/36 turns the response bytes into
    their repr: ``"b'line one\\nline two'"``, one line with literal ``\\n``.
    Read the raw response and decode it instead. API errors raise as before.
    """
    response = core.read_namespaced_pod_log(name=name, namespace=namespace, _preload_content=False, **kwargs)
    if isinstance(response, str):
        return response
    if isinstance(response, bytes | bytearray):
        return response.decode("utf-8", errors="replace")
    try:
        data = response.data
        return data.decode("utf-8", errors="replace") if isinstance(data, bytes | bytearray) else str(data or "")
    finally:
        release = getattr(response, "release_conn", None)
        if callable(release):
            release()


def safe(fn) -> Any:
    """Wrap a k8s call so API errors return a structured error string."""
    try:
        return fn()
    except ApiException as e:
        err = classify_api_error(e)
        from .monitor.scanner_health import report_api_error

        report_api_error(err)
        return err


def safe_list(list_all_fn, list_namespaced_fn, namespace: str = "ALL", **kwargs):
    """Dispatch to cluster-wide or namespaced K8s list, wrapped in safe()."""
    if namespace.upper() == "ALL":
        return safe(lambda: list_all_fn(**kwargs))
    return safe(lambda: list_namespaced_fn(namespace, **kwargs))


def age(ts: datetime | None) -> str:
    """Format a timestamp as a human-readable age string."""
    if ts is None:
        return "unknown"
    # Use astimezone to handle both naive and aware datetimes safely
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    delta = datetime.now(UTC) - ts.astimezone(UTC)
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"
